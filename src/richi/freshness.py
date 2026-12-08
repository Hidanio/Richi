"""Conditional TTL and local Git-drift freshness evaluation (zero LLM tokens).

Policies, group rules, per-record overrides and a bounded audit log live in the
SQLite ``metadata`` table (present in every schema 1..8) so no migration is
required and lexical search / ``tags[]`` stay untouched.

Evaluation is split into two explicit layers:
1. Pure SQLite evaluation (``evaluate_record`` / ``evaluate_records``) with no
   filesystem or Git subprocess I/O, used by ``recall``, ``brief`` and
   ``punisher``.
2. Bounded local Git-drift comparison (``scan_git_drift`` / ``apply_git_checks``)
   against local ``HEAD`` without checkout, fetch, or working-tree mutations,
   cached per database identity in a private ``.freshness.json`` sidecar for the
   map and CLI ``freshness status --check-git``.
"""

from datetime import date, datetime, timedelta, timezone
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import time

from . import private_files
from .errors import MemoryError
from .output import rendered as _render
from .revisions import next_timestamp


FORMAT = 1
POLICY_WORKSPACE_KEY = "freshness:policy:workspace"
POLICY_PROJECT_PREFIX = "freshness:policy:project:"
RULE_PREFIX = "freshness:rule:"
OVERRIDE_PREFIX = "freshness:override:"
LOG_PREFIX = "freshness-log:"
ACTION_LOG_PREFIX = "freshness-act:"
CLOCK_KEY = "freshness_clock"

MAX_STORED = 16000
MAX_LOG_STORED = 2 * MAX_STORED + 4096
MAX_RULES = 200
MAX_LOG = 200
MAX_REASON = 500
MAX_GLOBS = 32
MAX_TTL_DAYS = 36500
RECORD_SCAN_LIMIT = 5000
EDGE_SCAN_LIMIT = 10000
GIT_SCAN_SECONDS = 20.0
GIT_SCAN_SOURCES = 150
GIT_DIFF_LARGE_LINES = 40
CACHE_MAX_AGE_SECONDS = 24 * 3600

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}\Z")
MODES = ("pinned", "git_only", "calendar", "git_and_calendar", "inherit")
RULE_MODES = ("pinned", "git_only", "calendar", "git_and_calendar")
GIT_TRIGGERS = ("bytes", "contract_hash")
MIXED_MODES = ("git_only", "git_and_calendar")
MODE_STRICTNESS = {"git_and_calendar": 3, "calendar": 2, "git_only": 1, "pinned": 0}
CLASSES = ("code_git", "external", "hypothesis_quarantine", "living_confirmed")
EXTERNAL_SOURCE_TYPES = frozenset({
    "web", "web_page", "url", "report", "research_report",
    "benchmark", "external_doc", "article", "spec",
})
INTERNAL_SOURCE_TYPES = frozenset({
    "code", "pull_request", "user_instruction", "observation", "document", "test_run",
})
HISTORICAL_KINDS = frozenset({"task", "experiment", "investigation"})
HISTORICAL_WORK_STATES = frozenset({"done", "merged", "released"})
ENTRY_KINDS = frozenset({"task", "decision", "fact", "note", "investigation", "experiment", "procedure"})
ENTITY_KINDS = frozenset({"pull_request", "metric", "component", "concept", "document", "jira", "tool", "artifact"})
ALL_KINDS = ENTRY_KINDS | ENTITY_KINDS
RULE_KINDS = ENTRY_KINDS | (ENTITY_KINDS - {"artifact"})
ACTIONABLE_STATUSES = frozenset({
    "git_drift", "git_unverified", "stale", "quarantine_expired",
    "unverified", "future_date", "invalid_date",
})

BUILT_IN_DEFAULTS = {
    "code_git": {"mode": "git_only", "ttl_days": None, "git_trigger": "bytes"},
    "external": {"mode": "calendar", "ttl_days": 90},
    "hypothesis_quarantine": {"mode": "calendar", "ttl_days": 14},
    "living_confirmed": {"mode": "calendar", "ttl_days": 180},
}
BUILT_IN_MIXED_MODE = "git_only"
BUILT_IN_NOTIFY_THRESHOLD = 5
BUILT_IN_NOTIFY_DECISION_DRIFT = True

WRITING_ACTIONS = frozenset({"confirm", "set", "archive"})
WRITING_POLICY_ACTIONS = frozenset({"set", "reset", "rule-add", "rule-remove"})


def writes(args):
    """Return True when the parsed CLI arguments mutate the SQLite store."""
    if getattr(args, "command", None) != "freshness":
        return False
    action = getattr(args, "action", None)
    if action in WRITING_ACTIONS:
        return True
    if action == "policy":
        return getattr(args, "policy_action", None) in WRITING_POLICY_ACTIONS
    return False


def _error(message, code="invalid_request", **details):
    exc = MemoryError(message)
    exc.code = code
    if details:
        exc.details = details
    return exc


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _today_utc(as_of=None):
    if as_of is None:
        return datetime.now(timezone.utc).date()
    if isinstance(as_of, date) and not isinstance(as_of, datetime):
        return as_of
    if not isinstance(as_of, str):
        raise _error("as_of must be an ISO date (YYYY-MM-DD)")
    try:
        parsed = date.fromisoformat(as_of)
    except ValueError as exc:
        raise _error("as_of must be an ISO date (YYYY-MM-DD)") from exc
    if parsed.isoformat() != as_of:
        raise _error("as_of must be a canonical ISO date (YYYY-MM-DD)")
    return parsed


def _parse_date(value):
    if not isinstance(value, str) or not value:
        raise ValueError("timestamp is not a string")
    if len(value) == 10:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError("non-canonical ISO date")
        return parsed
    parsed_dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed_dt.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return parsed_dt.astimezone(timezone.utc).date()


def _storable(value):
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _dumps(value, *, limit=MAX_STORED):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if not _storable(text):
        raise _error("Value contains characters that cannot be encoded as UTF-8")
    if len(text.encode("utf-8")) > limit:
        raise _error("Freshness metadata record exceeds %d UTF-8 bytes" % limit, "limit")
    return text


def _short(value, limit=200):
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _clean_reason(value, *, required=False):
    if value is None:
        if required:
            raise _error("Provide a short --reason explaining why the card remains valid", "reason_required")
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value or not _storable(value):
        raise _error("reason must be a nonempty UTF-8 string without NUL bytes")
    text = " ".join(value.split())
    if len(text) > MAX_REASON:
        raise _error("reason must be at most %d characters" % MAX_REASON, "limit")
    return text


def _validate_rule_id(value):
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise _error("Rule ID must be 1-100 letters, digits, '.', '_', ':' or '-', starting with a letter or digit")
    return value


def _validate_ttl(value, *, allow_none=True):
    if value is None:
        if allow_none:
            return None
        raise _error("ttl_days must be an integer between 1 and %d" % MAX_TTL_DAYS)
    if type(value) is not int or not 1 <= value <= MAX_TTL_DAYS:
        raise _error("ttl_days must be an integer between 1 and %d" % MAX_TTL_DAYS)
    return value


def _validate_mode(value, *, allow_inherit=False):
    allowed = MODES if allow_inherit else RULE_MODES
    if not isinstance(value, str) or value not in allowed:
        raise _error("mode must be one of: " + ", ".join(allowed))
    return value


def _validate_git_trigger(value, *, allow_none=True):
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or value not in GIT_TRIGGERS:
        raise _error("git_trigger must be one of: " + ", ".join(GIT_TRIGGERS))
    return value


def _validate_globs(values):
    if values is None:
        return None
    if not isinstance(values, list) or not values or len(values) > MAX_GLOBS:
        raise _error("path_globs must be a list of 1 to %d glob patterns" % MAX_GLOBS)
    result = []
    for raw in values:
        if (not isinstance(raw, str) or not raw.strip() or len(raw) > 256
                or "\\" in raw or raw.startswith("/") or "\x00" in raw or not _storable(raw)):
            raise _error("Each path glob must be a normalized relative POSIX pattern")
        parts = raw.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise _error("Path globs cannot contain empty, '.' or '..' segments: " + _short(raw, 80))
        if raw not in result:
            result.append(raw)
    return result


def _validate_str_list(values, field, *, allowed=None, limit=32):
    if values is None:
        return None
    if not isinstance(values, list) or not values or len(values) > limit:
        raise _error("%s must be a list of 1 to %d strings" % (field, limit))
    result = []
    for item in values:
        if not isinstance(item, str) or not item.strip() or len(item) > 200 or "\x00" in item or not _storable(item):
            raise _error("Invalid value in " + field)
        if allowed is not None and item not in allowed:
            raise _error("%s contains unsupported value %r; allowed: %s" % (field, item, ", ".join(sorted(allowed))))
        if item not in result:
            result.append(item)
    return result


@functools.lru_cache(maxsize=512)
def _compile_glob(pattern):
    """Compile a POSIX path glob ('*', '?', '**', '**/') into a linear-time bitmask NFA."""
    ops, eps = [], []

    def add_state(op=None):
        ops.append(op)
        eps.append(0)
        return len(ops) - 1

    cur = add_state()
    index, length = 0, len(pattern)
    while index < length:
        if pattern[index:index + 3] == "**/":
            loop, skip = add_state(), add_state()
            ops[loop] = ("any", loop)
            slash = add_state(("lit", "/", skip))
            eps[cur] |= (1 << skip) | (1 << loop)
            eps[loop] |= 1 << slash
            cur, index = skip, index + 3
        elif pattern[index:index + 2] == "**":
            loop, skip = add_state(), add_state()
            ops[loop] = ("any", loop)
            eps[cur] |= 1 << loop
            eps[loop] |= 1 << skip
            cur, index = skip, index + 2
        elif pattern[index] == "*":
            loop, skip = add_state(), add_state()
            ops[loop] = ("not_slash", loop)
            eps[cur] |= 1 << loop
            eps[loop] |= 1 << skip
            cur, index = skip, index + 1
        elif pattern[index] == "?":
            nxt = add_state()
            ops[cur], cur, index = ("not_slash", nxt), nxt, index + 1
        else:
            nxt = add_state()
            ops[cur], cur, index = ("lit", pattern[index], nxt), nxt, index + 1

    closures = []
    for state in range(len(ops)):
        mask, stack = 1 << state, [state]
        while stack:
            new = eps[stack.pop()] & ~mask
            while new:
                lsb = new & -new
                mask |= lsb
                stack.append(lsb.bit_length() - 1)
                new ^= lsb
        closures.append(mask)

    steps = [
        None if op is None else (("lit", op[1], closures[op[2]]) if op[0] == "lit" else (op[0], closures[op[1]]))
        for op in ops
    ]
    return closures[0], 1 << cur, tuple(steps)


def _glob_match(path, pattern):
    active, accept_mask, steps = _compile_glob(pattern)
    for ch in path:
        if not active:
            return False
        nxt = 0
        rem = active
        while rem:
            lsb = rem & -rem
            st = steps[lsb.bit_length() - 1]
            if st is not None:
                if st[0] == "lit":
                    if ch == st[1]:
                        nxt |= st[2]
                elif st[0] == "any" or ch != "/":
                    nxt |= st[1]
            rem ^= lsb
        active = nxt
    return bool(active & accept_mask)


def _glob_prefix_len(pattern):
    """Length of the literal prefix before the first wildcard character."""
    for index, ch in enumerate(pattern):
        if ch in "*?[":
            return index
    return len(pattern)


def _decode_row(key, raw):
    """Decode a metadata JSON row; returns (parsed_dict, unsupported_level, error_message)."""
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_STORED:
        return None, None, "stored row exceeds size limit"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return None, None, "invalid JSON: " + _short(exc, 120)
    if not isinstance(data, dict):
        return None, None, "stored row is not a JSON object"
    requires = data.get("requires", FORMAT)
    if type(requires) is not int or requires < 1:
        return None, None, "invalid requires field"
    if requires > FORMAT:
        return None, requires, None
    fmt = data.get("format", FORMAT)
    if type(fmt) is not int or fmt < 1:
        return None, None, "invalid format field"
    return data, None, None


def _validate_stored_policy(key, data):
    scope = data.get("scope")
    project_id = data.get("project_id")
    if key == POLICY_WORKSPACE_KEY:
        if scope != "workspace" or project_id is not None:
            raise ValueError("workspace policy has invalid scope/project_id")
    else:
        expected_project = key[len(POLICY_PROJECT_PREFIX):]
        if scope != "project" or project_id != expected_project:
            raise ValueError("project policy key and project_id disagree")
    defaults = data.get("defaults")
    if defaults is not None:
        if not isinstance(defaults, dict):
            raise ValueError("defaults must be an object")
        for cls_name, cfg in defaults.items():
            if cls_name not in CLASSES:
                continue
            if not isinstance(cfg, dict):
                raise ValueError("defaults.%s must be an object" % cls_name)
            if "mode" in cfg and cfg["mode"] is not None:
                _validate_mode(cfg["mode"], allow_inherit=False)
            if "ttl_days" in cfg:
                _validate_ttl(cfg["ttl_days"], allow_none=True)
            if "git_trigger" in cfg:
                _validate_git_trigger(cfg["git_trigger"], allow_none=True)
    mixed = data.get("mixed_git_and_external")
    if mixed is not None and mixed not in MIXED_MODES:
        raise ValueError("invalid mixed_git_and_external")
    threshold = data.get("notify_threshold")
    if threshold is not None and (type(threshold) is not int or threshold < 0 or threshold > 10000):
        raise ValueError("invalid notify_threshold")
    notify_drift = data.get("notify_on_decision_git_drift")
    if notify_drift is not None and type(notify_drift) is not bool:
        raise ValueError("invalid notify_on_decision_git_drift")
    return data


def _validate_stored_rule(key, data):
    expected_id = key[len(RULE_PREFIX):]
    if data.get("id") != expected_id:
        raise ValueError("rule key and id disagree")
    _validate_rule_id(expected_id)
    scope, project_id = data.get("scope"), data.get("project_id")
    if not ((scope == "workspace" and project_id is None)
            or (scope == "project" and isinstance(project_id, str) and bool(project_id.strip()))):
        raise ValueError("invalid rule scope/project_id")
    priority = data.get("priority", 0)
    if type(priority) is not int or not -1000 <= priority <= 1000:
        raise ValueError("invalid rule priority")
    match = data.get("match")
    if not isinstance(match, dict):
        raise ValueError("rule match must be an object")
    _validate_globs(match.get("path_globs"))
    _validate_str_list(match.get("kinds"), "kinds", allowed=ALL_KINDS)
    _validate_str_list(match.get("source_types"), "source_types")
    _validate_str_list(match.get("arch_node_ids"), "arch_node_ids")
    _validate_str_list(match.get("arch_zones"), "arch_zones")
    if not any(match.get(k) for k in ("path_globs", "kinds", "source_types", "arch_node_ids", "arch_zones")):
        raise ValueError("rule match needs at least one selector")
    policy = data.get("policy")
    if not isinstance(policy, dict):
        raise ValueError("rule policy must be an object")
    _validate_mode(policy.get("mode"), allow_inherit=False)
    _validate_ttl(policy.get("ttl_days"), allow_none=True)
    _validate_git_trigger(policy.get("git_trigger"), allow_none=True)
    return data


def _validate_stored_override(key, data):
    expected_ref = key[len(OVERRIDE_PREFIX):]
    if data.get("ref") != expected_ref:
        raise ValueError("override key and ref disagree")
    _validate_mode(data.get("mode", "inherit"), allow_inherit=True)
    _validate_ttl(data.get("ttl_days"), allow_none=True)
    _validate_git_trigger(data.get("git_trigger"), allow_none=True)
    for field in ("snooze_until", "snooze_set_at"):
        val = data.get(field)
        if val is not None:
            _parse_date(val)
    for opt_field in ("snooze_knowledge_state", "snooze_verified_at"):
        val = data.get(opt_field)
        if val is not None and not isinstance(val, str):
            raise ValueError("invalid " + opt_field)
    return data


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _parse_utc_ts(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _within_as_of_ts(timestamp, max_dt):
    if max_dt is None:
        return True
    cdt = _parse_utc_ts(timestamp)
    return cdt is not None and cdt <= max_dt


def freshness_project_ids(conn, ref, record=None, *, max_edge_dt=None):
    """Resolve canonical freshness project scope for entry:, entity:, or edge: without core SCC imports."""
    family, _, ident = ref.partition(":")
    if family == "project":
        return [ident] if ident else []
    if family == "entry":
        if record is not None and "project_ids" in record and max_edge_dt is None:
            return sorted({p for p in (record.get("project_ids") or ()) if isinstance(p, str) and p})
        if not _table_exists(conn, "entry_projects"):
            return []
        return [
            r[0] for r in conn.execute(
                "SELECT project_id FROM entry_projects WHERE entry_id = ? ORDER BY project_id", (ident,)
            )
        ]
    if family == "entity":
        kind = record.get("kind") if isinstance(record, dict) else None
        if kind is None and _table_exists(conn, "entities"):
            row = conn.execute("SELECT kind FROM entities WHERE id = ?", (ident,)).fetchone()
            kind = row[0] if row else None
        if kind == "artifact":
            if max_edge_dt is not None:
                if not _table_exists(conn, "artifact_versions"):
                    return []
                rows = conn.execute(
                    "SELECT DISTINCT project_id, created_at FROM artifact_versions "
                    "WHERE entity_id = ? AND project_id IS NOT NULL AND closed = 1",
                    (ident,),
                ).fetchall()
                return sorted({r[0] for r in rows if _within_as_of_ts(r[1], max_edge_dt)})
            if not _table_exists(conn, "artifact_projects"):
                return []
            return [
                r[0] for r in conn.execute(
                    "SELECT project_id FROM artifact_projects WHERE entity_id = ? ORDER BY project_id", (ident,)
                )
            ]
        if not _table_exists(conn, "graph_edges"):
            return []
        pids = set()
        for to_ref, sources_raw, created_at, updated_at in conn.execute(
            "SELECT ge.to_ref, ge.sources, ge.created_at, ge.updated_at FROM graph_edges ge "
            "JOIN projects p ON ge.to_ref = 'project:' || p.id "
            "WHERE ge.from_ref = ? AND ge.kind = 'used_in' AND ge.knowledge_state = 'confirmed'",
            (ref,),
        ):
            try:
                has_src = bool(json.loads(sources_raw))
            except (TypeError, ValueError):
                has_src = False
            if has_src and _within_as_of_ts(created_at, max_edge_dt) and _within_as_of_ts(updated_at, max_edge_dt):
                pids.add(to_ref[8:])
        if kind == "tool" and _table_exists(conn, "entry_projects"):
            for pid, sources_raw, edge_created, edge_updated, entry_created, entry_updated in conn.execute(
                "SELECT ep.project_id, ge.sources, ge.created_at, ge.updated_at, e.created_at, e.updated_at "
                "FROM graph_edges ge "
                "JOIN entries e ON e.id = substr(ge.from_ref, 7) AND substr(ge.from_ref, 1, 6) = 'entry:' "
                "JOIN entry_projects ep ON ep.entry_id = e.id "
                "WHERE ge.to_ref = ? AND ge.kind = 'uses_tool' AND ge.knowledge_state = 'confirmed' "
                "AND e.knowledge_state = 'confirmed'",
                (ref,),
            ):
                try:
                    has_src = bool(json.loads(sources_raw))
                except (TypeError, ValueError):
                    has_src = False
                if (has_src and _within_as_of_ts(edge_created, max_edge_dt)
                        and _within_as_of_ts(edge_updated, max_edge_dt)
                        and _within_as_of_ts(entry_created, max_edge_dt)
                        and _within_as_of_ts(entry_updated, max_edge_dt)):
                    pids.add(pid)
        return sorted(pids)
    if family == "edge":
        from_ref = record.get("from_ref") if isinstance(record, dict) else None
        to_ref = record.get("to_ref") if isinstance(record, dict) else None
        if (not from_ref or not to_ref) and _table_exists(conn, "graph_edges"):
            row = conn.execute("SELECT from_ref, to_ref FROM graph_edges WHERE id = ?", (ident,)).fetchone()
            if row:
                from_ref, to_ref = row[0], row[1]
        pids = set()
        for ep in (from_ref, to_ref):
            if isinstance(ep, str) and ep and not ep.startswith("edge:"):
                pids.update(freshness_project_ids(conn, ep, max_edge_dt=max_edge_dt))
        return sorted(pids)
    return []


def _reconstruct_historical_metadata(conn, raw_rows, max_dt):
    """Filter or walk back freshness:* rows (including deleted/reset keys) to max_dt."""
    state_prefixes = (POLICY_WORKSPACE_KEY, POLICY_PROJECT_PREFIX, RULE_PREFIX, OVERRIDE_PREFIX)
    log_entries = []
    for raw, in conn.execute(
        "SELECT value FROM metadata WHERE key >= 'freshness-log:' AND key < 'freshness-log;' ORDER BY key DESC"
    ):
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_LOG_STORED:
            continue
        try:
            item = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(item, dict) and isinstance(item.get("key"), str) and "before" in item:
            if item["key"].startswith(state_prefixes):
                log_entries.append(item)

    candidate_keys = set(raw_rows) | {item["key"] for item in log_entries}
    result = {}
    for key in sorted(candidate_keys):
        current = raw_rows.get(key)
        need_walk = current is None
        if isinstance(current, dict):
            c_upd = _parse_utc_ts(current.get("updated_at"))
            c_cre = _parse_utc_ts(current.get("created_at") or current.get("updated_at"))
            if (c_upd is not None and c_upd > max_dt) or (c_cre is not None and c_cre > max_dt):
                need_walk = True
        if need_walk:
            for item in log_entries:
                if item.get("key") != key:
                    continue
                after_obj = item.get("after")
                item_dt = _parse_utc_ts(
                    (after_obj.get("updated_at") if isinstance(after_obj, dict) else None)
                    or item.get("updated_at")
                    or item.get("recorded_at")
                )
                if item_dt is None or item_dt > max_dt:
                    before = item.get("before")
                    current = before if isinstance(before, dict) else None
                else:
                    break
        if isinstance(current, dict):
            fin_cre = _parse_utc_ts(current.get("created_at") or current.get("updated_at"))
            fin_upd = _parse_utc_ts(current.get("updated_at"))
            if (fin_cre is not None and fin_cre <= max_dt) and (fin_upd is not None and fin_upd <= max_dt):
                result[key] = current
    return result


def load_store(conn, *, max_updated_at=None):
    """Read all freshness policies, overrides, tracker items and pending decisions once."""
    max_dt = _parse_utc_ts(max_updated_at) if max_updated_at is not None else None
    workspace_policy = None
    project_policies = {}
    rules = []
    overrides = {}
    invalid_policies = []
    unsupported_policies = []

    if _table_exists(conn, "metadata"):
        decoded_rows = {}
        for key, raw in conn.execute(
            "SELECT key, value FROM metadata WHERE key GLOB 'freshness:*' ORDER BY key"
        ):
            data, req_level, err = _decode_row(key, raw)
            if req_level is not None:
                unsupported_policies.append({"key": _short(key, 120), "requires": req_level, "supported": FORMAT})
                continue
            if err is not None:
                invalid_policies.append({"key": _short(key, 120), "error": err})
                continue
            decoded_rows[key] = data

        if max_dt is not None:
            decoded_rows = _reconstruct_historical_metadata(conn, decoded_rows, max_dt)

        for key, data in sorted(decoded_rows.items()):
            try:
                if key == POLICY_WORKSPACE_KEY:
                    workspace_policy = _validate_stored_policy(key, data)
                elif key.startswith(POLICY_PROJECT_PREFIX):
                    parsed = _validate_stored_policy(key, data)
                    project_policies[parsed["project_id"]] = parsed
                elif key.startswith(RULE_PREFIX):
                    rules.append(_validate_stored_rule(key, data))
                elif key.startswith(OVERRIDE_PREFIX):
                    parsed = _validate_stored_override(key, data)
                    overrides[parsed["ref"]] = parsed
            except (ValueError, MemoryError) as exc:
                invalid_policies.append({"key": _short(key, 120), "error": _short(exc, 160)})

    tracker_todos = set()
    tracker_tasks = set()
    if _table_exists(conn, "tracker_items"):
        if max_dt is not None and _table_exists(conn, "entries"):
            for entry_id, role, created_at in conn.execute(
                "SELECT DISTINCT ti.entry_id, ti.role, e.created_at "
                "FROM tracker_items ti JOIN entries e ON e.id = ti.entry_id"
            ):
                if _within_as_of_ts(created_at, max_dt):
                    (tracker_todos if role == "todo" else tracker_tasks).add(entry_id)
        else:
            for entry_id, role in conn.execute("SELECT DISTINCT entry_id, role FROM tracker_items"):
                (tracker_todos if role == "todo" else tracker_tasks).add(entry_id)

    pending_decision_entries = set()
    if _table_exists(conn, "metadata") and _table_exists(conn, "entries"):
        prefix = "decision-card:v1:"
        for entry_id, entry_updated, raw in conn.execute(
            "SELECT e.id, e.updated_at, m.value FROM metadata m "
            "JOIN entries e ON e.id = substr(m.key, ?) WHERE m.key GLOB ?",
            (len(prefix) + 1, prefix + "*"),
        ):
            try:
                saved = json.loads(raw)
                if (isinstance(saved, dict) and saved.get("updated_at") == entry_updated
                        and isinstance(saved.get("card"), dict)
                        and isinstance(saved["card"].get("decision"), dict)
                        and saved["card"]["decision"].get("status") == "pending"):
                    pending_decision_entries.add(entry_id)
            except (TypeError, ValueError):
                continue

    return {
        "workspace_policy": workspace_policy,
        "project_policies": project_policies,
        "rules": rules,
        "overrides": overrides,
        "invalid_policies": invalid_policies,
        "unsupported_policies": unsupported_policies,
        "tracker_todos": tracker_todos,
        "tracker_tasks": tracker_tasks,
        "pending_decision_entries": pending_decision_entries,
    }


def _decode_sources(record, family):
    if family == "relation":
        src = record.get("source")
        if isinstance(src, str) and src.strip():
            return [{"reference": src}]
        return []
    raw = record.get("sources", [])
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict) and isinstance(item.get("reference"), str) and item["reference"].strip()]


_LEGACY_GIT_RE = re.compile(r"git:([0-9a-f]{40}|[0-9a-f]{64})(?::(.+))?\Z")


def sources_fingerprint(sources):
    """Return a canonical SHA-256 hex digest of Git-bearing source declarations."""
    if not sources:
        return ""
    if isinstance(sources, str):
        try:
            sources = json.loads(sources)
        except (TypeError, ValueError):
            return ""
    if not isinstance(sources, list):
        return ""
    items = []
    for idx, src in enumerate(sources, 1):
        if not isinstance(src, dict):
            continue
        if isinstance(src.get("git"), dict):
            g = src["git"]
            items.append([idx, "git", g.get("repo_id"), g.get("path"), g.get("commit"), g.get("blob"), src.get("sha256")])
        else:
            ref_str = src.get("reference", "")
            if isinstance(ref_str, str) and _LEGACY_GIT_RE.fullmatch(ref_str):
                items.append([idx, "legacy", ref_str, src.get("sha256")])
    if not items:
        return ""
    return hashlib.sha256(json.dumps(items, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _inspect_sources(sources):
    """Extract Git paths, external-source flag and unanchored-code hint without repo I/O."""
    from . import git_evidence

    git_paths = []
    has_git_anchor = False
    has_structured_git = False
    has_legacy_git = False
    has_external = False
    has_code_without_anchor = False

    for source in sources:
        ref_str = source.get("reference", "")
        src_type = source.get("type")
        if "git" in source:
            try:
                anchor = git_evidence.validate_anchor(source)["git"]
                has_git_anchor = True
                has_structured_git = True
                if anchor["path"] not in git_paths:
                    git_paths.append(anchor["path"])
            except ValueError:
                pass
        elif ref_str.startswith("git:"):
            match = _LEGACY_GIT_RE.fullmatch(ref_str)
            if not match:
                has_code_without_anchor = True
            else:
                path = match.group(2)
                if path is not None:
                    try:
                        git_evidence.normalize_path(path)
                        has_git_anchor = True
                        has_legacy_git = True
                        if path not in git_paths:
                            git_paths.append(path)
                    except ValueError:
                        has_code_without_anchor = True
                else:
                    has_code_without_anchor = True
        else:
            if src_type == "code":
                has_code_without_anchor = True
            if src_type in EXTERNAL_SOURCE_TYPES:
                has_external = True
            elif (src_type not in INTERNAL_SOURCE_TYPES
                  and (ref_str.startswith("http://") or ref_str.startswith("https://"))):
                has_external = True

    return {
        "has_git_anchor": has_git_anchor,
        "has_structured_git": has_structured_git,
        "has_legacy_git": has_legacy_git,
        "git_paths": git_paths,
        "has_external_sources": has_external,
        "unanchored_code": (not has_git_anchor) and has_code_without_anchor,
    }


def effective_workspace_settings(store, project_id=None):
    """Return effective auto-class defaults and notification thresholds for workspace or project."""
    defaults = {cls: dict(cfg) for cls, cfg in BUILT_IN_DEFAULTS.items()}
    mixed = BUILT_IN_MIXED_MODE
    notify_threshold = BUILT_IN_NOTIFY_THRESHOLD
    notify_drift = BUILT_IN_NOTIFY_DECISION_DRIFT
    sources = {cls: "builtin" for cls in CLASSES}

    def merge(policy, label):
        nonlocal mixed, notify_threshold, notify_drift
        if not policy:
            return
        for cls, cfg in (policy.get("defaults") or {}).items():
            if cls not in defaults or not isinstance(cfg, dict):
                continue
            for key in ("mode", "ttl_days", "git_trigger"):
                if key in cfg:
                    defaults[cls][key] = cfg[key]
            if defaults[cls].get("mode") in ("git_only", "pinned"):
                defaults[cls]["ttl_days"] = None
            sources[cls] = label
        if policy.get("mixed_git_and_external") is not None:
            mixed = policy["mixed_git_and_external"]
        if policy.get("notify_threshold") is not None:
            notify_threshold = policy["notify_threshold"]
        if policy.get("notify_on_decision_git_drift") is not None:
            notify_drift = policy["notify_on_decision_git_drift"]

    merge(store.get("workspace_policy"), "workspace")
    if project_id and project_id in store.get("project_policies", {}):
        merge(store["project_policies"][project_id], "project:" + project_id)

    return {
        "defaults": defaults,
        "sources": sources,
        "mixed_git_and_external": mixed,
        "notify_threshold": notify_threshold,
        "notify_on_decision_git_drift": notify_drift,
    }


def _resolve_project_defaults(store, project_ids, auto_class):
    """Merge Level 6 -> 5 -> 4 defaults, breaking multi-project ties strictly."""
    ws_eff = effective_workspace_settings(store)
    matching = [pid for pid in (project_ids or ()) if pid in store.get("project_policies", {})]
    if not matching:
        cfg = dict(ws_eff["defaults"][auto_class])
        return cfg, ws_eff["sources"][auto_class], ws_eff["mixed_git_and_external"], False

    candidates = []
    for pid in matching:
        eff = effective_workspace_settings(store, pid)
        cfg = dict(eff["defaults"][auto_class])
        mode = cfg["mode"]
        ttl = cfg.get("ttl_days")
        key = (-MODE_STRICTNESS.get(mode, 0), ttl if ttl is not None else MAX_TTL_DAYS + 1, pid)
        candidates.append((key, cfg, eff["sources"][auto_class], eff["mixed_git_and_external"]))
    candidates.sort(key=lambda item: item[0])
    _, best_cfg, best_source, best_mixed = candidates[0]
    return best_cfg, best_source, best_mixed, len(candidates) > 1


def _match_rule(rule, record, source_info, sources):
    """Return (matched, specificity_tuple) for one rule against a record."""
    match = rule["match"]
    # Future richi arch selectors never false-match before an arch index exists.
    if match.get("arch_node_ids") or match.get("arch_zones"):
        return False, (0, 0)
    best_kind = 0
    best_prefix = 0
    if match.get("path_globs"):
        git_paths = source_info["git_paths"]
        matched_prefixes = [
            _glob_prefix_len(glob) for glob in match["path_globs"]
            for path in git_paths if _glob_match(path, glob)
        ]
        if not matched_prefixes:
            return False, (0, 0)
        best_kind = max(best_kind, 3)
        best_prefix = max(matched_prefixes)
    if match.get("kinds"):
        if record.get("kind") not in match["kinds"]:
            return False, (0, 0)
        best_kind = max(best_kind, 1)
    if match.get("source_types"):
        rec_types = {src.get("type") for src in sources if src.get("type")}
        if not rec_types.intersection(match["source_types"]):
            return False, (0, 0)
        best_kind = max(best_kind, 1)
    return True, (best_kind, best_prefix)


def _pick_rule(rules, record, source_info, sources):
    matched = []
    for rule in rules:
        ok, spec = _match_rule(rule, record, source_info, sources)
        if not ok:
            continue
        policy = rule["policy"]
        mode = policy["mode"]
        ttl = policy.get("ttl_days")
        sort_key = (
            -rule.get("priority", 0),
            -spec[0],
            -spec[1],
            -MODE_STRICTNESS.get(mode, 0),
            ttl if ttl is not None else MAX_TTL_DAYS + 1,
            rule["id"],
        )
        matched.append((sort_key, rule))
    if not matched:
        return None, []
    matched.sort(key=lambda item: item[0])
    return matched[0][1], [item[1]["id"] for item in matched]


def _recheck_message(status, freshness_class, age_days, ttl_days, policy_source, git_summary=None):
    if status == "invalid_date":
        return "verified_at is not a valid ISO date or timezone-aware timestamp."
    if status == "future_date":
        return "verified_at is later than the evaluation date (%sd); check chronology." % age_days
    if status == "git_drift":
        deleted = (git_summary or {}).get("deleted", 0)
        changed = (git_summary or {}).get("changed", 0)
        if deleted and changed:
            return "Referenced Git files changed (%d) or were deleted (%d); verify conclusions against current code." % (changed, deleted)
        if deleted:
            return "Referenced Git file was deleted in HEAD; verify whether this record still applies."
        return "Referenced Git file changed in HEAD; verify whether this record still applies."
    if status == "git_unverified":
        return "Some Git evidence was unavailable or not checked; code applicability remains unassessed."
    if status == "unverified":
        return "No verified_at is recorded."
    if status == "quarantine_expired":
        return "Unconfirmed hypothesis quarantine expired (%dd >= %dd, policy=%s)." % (age_days, ttl_days, policy_source)
    if status == "stale":
        label = "External source" if freshness_class == "external" else "Recorded knowledge"
        return "%s TTL expired (%dd >= %dd, class=%s, policy=%s)." % (label, age_days, ttl_days, freshness_class, policy_source)
    return None


def _summarize_git_results(git_results):
    if not git_results:
        return None
    counts = {"unchanged": 0, "changed": 0, "deleted": 0, "unavailable": 0}
    not_checked = 0
    drifted_paths = []
    max_lines = 0
    for item in git_results:
        st = item.get("status")
        if st in counts:
            counts[st] += 1
        elif st == "not_checked":
            not_checked += 1
        if st in ("changed", "deleted"):
            path = item.get("path")
            if path and path not in drifted_paths:
                drifted_paths.append(path)
            diff_stat = item.get("diff_stat") or {}
            lines = diff_stat.get("lines") or 0
            if lines > max_lines:
                max_lines = lines
    counts["not_checked"] = not_checked
    counts["drifted_paths"] = sorted(drifted_paths)
    counts["max_diff_lines"] = max_lines
    return counts


def evaluate_record(record, ref, store, *, as_of=None, stale_days_override=None, git_results=None, project_ids=None):
    """Evaluate one record deterministically against policies and optional Git check results."""
    today = _today_utc(as_of)
    family = ref.partition(":")[0]
    state = record.get("knowledge_state")
    sources = _decode_sources(record, family)
    source_info = _inspect_sources(sources)
    override = store.get("overrides", {}).get(ref)
    git_summary = _summarize_git_results(git_results)
    is_managed_artifact = family == "entity" and record.get("kind") == "artifact"

    def build_result(status, fclass, mode, policy_source, *, ttl_days=None, anchor_date=None,
                     age_days=None, expires_at=None, needs_recheck=False, recheck_code=None,
                     snoozed_until=None, git_trigger=None, multi_match=False, matched_rules=()):
        reason = _recheck_message(status, fclass, age_days, ttl_days, policy_source, git_summary) if needs_recheck else None
        result = {
            "ref": ref,
            "status": status,
            "class": fclass,
            "mode": mode,
            "policy_source": policy_source,
            "needs_recheck": needs_recheck,
            "recheck_code": recheck_code,
            "recheck_reason": reason,
            "age_days": age_days,
            "ttl_days": ttl_days,
            "anchor_date": anchor_date.isoformat() if anchor_date else None,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "snoozed_until": snoozed_until,
            "has_git_anchor": source_info["has_git_anchor"],
            "git_paths": list(source_info["git_paths"]),
            "has_external_sources": source_info["has_external_sources"],
            "unanchored_code": source_info["unanchored_code"],
            "pinned": mode == "pinned",
        }
        if git_trigger is not None:
            result["git_trigger"] = git_trigger
            if git_trigger == "contract_hash":
                result["git_trigger_effective"] = "bytes"
                result["git_trigger_fallback"] = "no_contract_hash"
            else:
                result["git_trigger_effective"] = git_trigger
        if git_summary is not None:
            result["git_summary"] = git_summary
        if multi_match or matched_rules:
            result["policy_trace"] = {"multi_match": multi_match, "matched_rules": list(matched_rules)}
        return result

    has_policy_override = bool(
        override is not None
        and (
            override.get("mode", "inherit") != "inherit"
            or override.get("ttl_days") is not None
            or override.get("git_trigger") is not None
        )
    )

    # 0. Validate verified_at syntax and future chronology first so corrupt/future dates are never masked.
    verified_raw = record.get("verified_at")
    verified_date = None
    if verified_raw:
        try:
            verified_date = _parse_date(verified_raw)
        except (TypeError, ValueError, OverflowError):
            pre_cls = "link" if family in ("edge", "relation") else ("hypothesis_quarantine" if state == "hypothesis" else "living_confirmed")
            return build_result("invalid_date", pre_cls, "calendar", "builtin",
                                needs_recheck=True, recheck_code="invalid_verification_date")
    if verified_date is not None and (today - verified_date).days < 0:
        pre_cls = "link" if family in ("edge", "relation") else ("hypothesis_quarantine" if state == "hypothesis" else "living_confirmed")
        return build_result("future_date", pre_cls, "calendar", "builtin",
                            anchor_date=verified_date, age_days=(today - verified_date).days,
                            needs_recheck=True, recheck_code="verification_after_as_of")

    # 1. Exempt short-circuits (snooze-only overrides do not strip automatic exemptions)
    if state == "superseded":
        return build_result("exempt", "superseded", "exempt", "state:superseded", anchor_date=verified_date)
    if family == "entry" and record.get("id") in store.get("tracker_todos", ()):
        return build_result("exempt", "tracker_todo", "exempt", "tracker:todo", anchor_date=verified_date)
    if family == "entry" and state == "hypothesis" and not has_policy_override and record.get("id") in store.get("tracker_tasks", ()):
        return build_result("exempt", "tracker_task", "exempt", "tracker:task", anchor_date=verified_date)
    if is_managed_artifact and not has_policy_override:
        return build_result("exempt", "artifact", "exempt", "entity:artifact", anchor_date=verified_date)
    if (family == "entry" and state == "confirmed" and not has_policy_override
            and record.get("kind") in HISTORICAL_KINDS
            and record.get("work_state") in HISTORICAL_WORK_STATES
            and record.get("id") not in store.get("pending_decision_entries", ())):
        if verified_date is None:
            return build_result("unverified", "historical", "exempt", "state:historical",
                                needs_recheck=True, recheck_code="missing_verification_date")
        return build_result("exempt", "historical", "exempt", "state:historical",
                            anchor_date=verified_date, age_days=(today - verified_date).days)

    # 2. Links (graph_edges and relations) without explicit policy override are exempt from calendar TTL,
    #    but still surface invalid/future dates and explicit Git drift.
    if family in ("edge", "relation") and not has_policy_override:
        return _evaluate_link(record, ref, state, today, git_summary, build_result)

    # 3. Auto-class (Layer A)
    if state == "hypothesis":
        auto_class = "hypothesis_quarantine"
    elif source_info["has_git_anchor"]:
        auto_class = "code_git"
    elif source_info["has_external_sources"]:
        auto_class = "external"
    else:
        auto_class = "living_confirmed"

    eff_projects = list(project_ids) if project_ids is not None else list(record.get("project_ids") or ())
    base_cfg, policy_source, mixed_mode, multi_match = _resolve_project_defaults(store, eff_projects, auto_class)
    mode = base_cfg["mode"]
    ttl_days = base_cfg.get("ttl_days")
    git_trigger = base_cfg.get("git_trigger")

    if auto_class == "code_git" and source_info["has_external_sources"] and mixed_mode == "git_and_calendar":
        ext_cfg, _, _, _ = _resolve_project_defaults(store, eff_projects, "external")
        mode = "git_and_calendar"
        ttl_days = ext_cfg.get("ttl_days", 90)

    if stale_days_override is not None and auto_class == "living_confirmed":
        ttl_days = stale_days_override
        policy_source = "cli:--stale-days"

    # 4. Group rules (Level 3 workspace, then Level 2 project)
    matched_rules = []
    ws_rules = [r for r in store.get("rules", ()) if r["scope"] == "workspace"]
    proj_rules = [r for r in store.get("rules", ()) if r["scope"] == "project" and r["project_id"] in eff_projects]
    rule, candidates = _pick_rule(proj_rules, record, source_info, sources)
    if rule is None:
        rule, candidates = _pick_rule(ws_rules, record, source_info, sources)
    if rule is not None:
        rpol = rule["policy"]
        mode = rpol["mode"]
        if rpol.get("ttl_days") is not None or mode in ("pinned", "git_only"):
            ttl_days = rpol.get("ttl_days")
        if rpol.get("git_trigger") is not None:
            git_trigger = rpol["git_trigger"]
        policy_source = "rule:" + rule["id"]
        matched_rules = candidates
        if len(candidates) > 1:
            multi_match = True

    # 5. Per-record override (Level 1)
    snooze_until_str = None
    snooze_set_at = None
    if override is not None:
        ov_mode = override.get("mode", "inherit")
        if ov_mode != "inherit":
            mode = ov_mode
            if override.get("ttl_days") is not None or mode in ("pinned", "git_only"):
                ttl_days = override.get("ttl_days")
            policy_source = "override:" + ref
        if override.get("git_trigger") is not None:
            git_trigger = override["git_trigger"]
        snooze_until_str = override.get("snooze_until")
        snooze_set_at = override.get("snooze_set_at")

    if mode in ("pinned", "git_only"):
        ttl_days = None
    elif ttl_days is None:
        if mode in ("calendar", "git_and_calendar"):
            fallback_cls = "external" if source_info["has_external_sources"] else "living_confirmed"
            fb_cfg, _, _, _ = _resolve_project_defaults(store, eff_projects, fallback_cls)
            ttl_days = fb_cfg.get("ttl_days") or BUILT_IN_DEFAULTS[fallback_cls]["ttl_days"]
        else:
            ttl_days = BUILT_IN_DEFAULTS.get(auto_class, BUILT_IN_DEFAULTS["living_confirmed"])["ttl_days"]

    # 6. Anchor date & priority table (Section 2.4; verified_date already parsed in step 0)
    anchor_date = verified_date
    if anchor_date is None and (state == "hypothesis" or is_managed_artifact):
        for fallback_field in ("updated_at", "created_at"):
            raw_ts = record.get(fallback_field)
            if raw_ts:
                try:
                    anchor_date = _parse_date(raw_ts)
                    break
                except (TypeError, ValueError, OverflowError):
                    pass

    age_days = (today - anchor_date).days if anchor_date is not None else None
    expires_at = (anchor_date + timedelta(days=ttl_days)) if (anchor_date is not None and ttl_days is not None) else None

    if age_days is not None and age_days < 0:
        return build_result("future_date", auto_class, mode, policy_source, ttl_days=ttl_days,
                            anchor_date=anchor_date, age_days=age_days, expires_at=expires_at,
                            needs_recheck=True, recheck_code="verification_after_as_of",
                            git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)

    if mode != "calendar":
        if git_summary and (git_summary["changed"] or git_summary["deleted"]):
            code = "git_source_deleted" if git_summary["deleted"] else "git_source_changed"
            return build_result("git_drift", auto_class, mode, policy_source, ttl_days=ttl_days,
                                anchor_date=anchor_date, age_days=age_days, expires_at=expires_at,
                                needs_recheck=True, recheck_code=code,
                                git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)

        if git_summary and (git_summary["unavailable"] or git_summary["not_checked"]):
            return build_result("git_unverified", auto_class, mode, policy_source, ttl_days=ttl_days,
                                anchor_date=anchor_date, age_days=age_days, expires_at=expires_at,
                                needs_recheck=True, recheck_code="git_source_unavailable",
                                git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)

    if family in ("edge", "relation") and mode == "pinned":
        return build_result("pinned", auto_class, mode, policy_source,
                            anchor_date=anchor_date, age_days=age_days,
                            needs_recheck=False, git_trigger=git_trigger,
                            multi_match=multi_match, matched_rules=matched_rules)

    if state == "confirmed" and anchor_date is None:
        return build_result("unverified", auto_class, mode, policy_source, ttl_days=ttl_days,
                            needs_recheck=True, recheck_code="missing_verified_at",
                            git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)

    if mode == "pinned":
        return build_result("pinned", auto_class, mode, policy_source,
                            anchor_date=anchor_date, age_days=age_days,
                            needs_recheck=False, git_trigger=git_trigger,
                            multi_match=multi_match, matched_rules=matched_rules)

    # Active snooze: strictly as_of < snooze_until, unless verified_at or knowledge_state changed
    if snooze_until_str:
        try:
            snooze_date = _parse_date(snooze_until_str)
            snooze_origin = _parse_date(snooze_set_at) if snooze_set_at else None
            invalidated = bool(verified_date is not None and snooze_origin is not None and verified_date > snooze_origin)
            if not invalidated and override is not None:
                if ("snooze_knowledge_state" in override and override["snooze_knowledge_state"] is not None
                        and state != override["snooze_knowledge_state"]):
                    invalidated = True
                if ("snooze_verified_at" in override
                        and (verified_raw or None) != override["snooze_verified_at"]):
                    invalidated = True
            if not invalidated and today < snooze_date:
                return build_result("snoozed", auto_class, mode, policy_source, ttl_days=ttl_days,
                                    anchor_date=anchor_date, age_days=age_days, expires_at=expires_at,
                                    needs_recheck=False, snoozed_until=snooze_until_str,
                                    git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)
        except (TypeError, ValueError, OverflowError):
            pass

    if auto_class == "hypothesis_quarantine" and ttl_days is not None and age_days is not None and age_days >= ttl_days:
        return build_result("quarantine_expired", auto_class, mode, policy_source, ttl_days=ttl_days,
                            anchor_date=anchor_date, age_days=age_days, expires_at=expires_at,
                            needs_recheck=True, recheck_code="hypothesis_quarantine_expired",
                            git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)

    if mode in ("calendar", "git_and_calendar") and ttl_days is not None and age_days is not None and age_days >= ttl_days:
        return build_result("stale", auto_class, mode, policy_source, ttl_days=ttl_days,
                            anchor_date=anchor_date, age_days=age_days, expires_at=expires_at,
                            needs_recheck=True, recheck_code="ttl_expired",
                            git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)

    return build_result("fresh", auto_class, mode, policy_source, ttl_days=ttl_days,
                        anchor_date=anchor_date, age_days=age_days, expires_at=expires_at,
                        needs_recheck=False, git_trigger=git_trigger,
                        multi_match=multi_match, matched_rules=matched_rules)


def _evaluate_link(record, ref, state, today, git_summary, build_result):
    verified_raw = record.get("verified_at")
    verified_date = None
    if verified_raw:
        try:
            verified_date = _parse_date(verified_raw)
        except (TypeError, ValueError, OverflowError):
            return build_result("invalid_date", "link", "exempt", "link:default",
                                needs_recheck=True, recheck_code="invalid_verification_date")
    age_days = (today - verified_date).days if verified_date is not None else None
    if age_days is not None and age_days < 0:
        return build_result("future_date", "link", "exempt", "link:default",
                            anchor_date=verified_date, age_days=age_days,
                            needs_recheck=True, recheck_code="verification_after_as_of")
    if git_summary and (git_summary["changed"] or git_summary["deleted"]):
        code = "git_source_deleted" if git_summary["deleted"] else "git_source_changed"
        return build_result("git_drift", "link", "exempt", "link:default",
                            anchor_date=verified_date, age_days=age_days,
                            needs_recheck=True, recheck_code=code)
    if git_summary and (git_summary["unavailable"] or git_summary["not_checked"]):
        return build_result("git_unverified", "link", "exempt", "link:default",
                            anchor_date=verified_date, age_days=age_days,
                            needs_recheck=True, recheck_code="git_source_unavailable")
    return build_result("exempt", "link", "exempt", "link:default",
                        anchor_date=verified_date, age_days=age_days, needs_recheck=False)


def apply_git_checks(evaluation, git_results):
    """Overlay observed Git check results onto an existing SQLite evaluation without re-reading SQLite."""
    summary = _summarize_git_results(git_results)
    if not summary:
        return evaluation
    updated = dict(evaluation, git_summary=summary)
    if (evaluation.get("status") in ("invalid_date", "future_date")
            or evaluation.get("mode") == "calendar"
            or evaluation.get("class") in ("superseded", "tracker_todo", "tracker_task", "historical", "artifact")):
        return updated
    if summary["changed"] or summary["deleted"]:
        code = "git_source_deleted" if summary["deleted"] else "git_source_changed"
        updated.update(
            status="git_drift",
            needs_recheck=True,
            recheck_code=code,
            recheck_reason=_recheck_message("git_drift", evaluation["class"], evaluation.get("age_days"),
                                            evaluation.get("ttl_days"), evaluation.get("policy_source"), summary),
        )
    elif summary["unavailable"] or summary["not_checked"]:
        if evaluation.get("status") != "git_drift" and (evaluation.get("status") != "exempt" or evaluation.get("class") == "link"):
            updated.update(
                status="git_unverified",
                needs_recheck=True,
                recheck_code="git_source_unavailable",
                recheck_reason=_recheck_message("git_unverified", evaluation["class"], evaluation.get("age_days"),
                                                evaluation.get("ttl_days"), evaluation.get("policy_source"), summary),
            )
    return updated


def compact_card_view(evaluation):
    """Minimal freshness summary attached to recall and brief cards."""
    view = {
        "status": evaluation["status"],
        "class": evaluation["class"],
        "mode": evaluation["mode"],
        "policy_source": evaluation["policy_source"],
    }
    for key in ("age_days", "ttl_days", "expires_at", "snoozed_until"):
        if evaluation.get(key) is not None:
            view[key] = evaluation[key]
    if evaluation.get("has_external_sources") and evaluation["class"] == "code_git":
        view["has_external_sources"] = True
    return view


# ---------------------------------------------------------------------------
# Private .freshness.json sidecar cache (bound to inode + store uuid/generation)
# ---------------------------------------------------------------------------

def cache_path(database):
    db = Path(database)
    return db.with_name(db.name + ".freshness.json")


def _db_uuid_and_generation(conn):
    if conn is None or not _table_exists(conn, "metadata"):
        return None, None
    vals = dict(conn.execute(
        "SELECT key, value FROM metadata WHERE key IN ('artifact_store_uuid', 'artifact_generation')"
    ).fetchall())
    suuid = vals.get("artifact_store_uuid")
    gen = vals.get("artifact_generation")
    return (suuid if isinstance(suuid, str) and suuid else None,
            gen if isinstance(gen, str) and gen else None)


def _store_identity(database, conn=None):
    info = Path(database).stat()
    inode = [info.st_dev, info.st_ino]
    suuid, gen = _db_uuid_and_generation(conn)
    return {"inode": inode, "uuid": suuid, "generation": gen}


def _identity_matches(stored, database, conn=None):
    info = Path(database).stat()
    cur_inode = [info.st_dev, info.st_ino]
    if isinstance(stored, list):
        return stored == cur_inode
    if not isinstance(stored, dict):
        return False
    if stored.get("inode") != cur_inode:
        return False
    if conn is not None:
        cur_uuid, cur_gen = _db_uuid_and_generation(conn)
        prev_uuid, prev_gen = stored.get("uuid"), stored.get("generation")
        if prev_uuid is not None and cur_uuid != prev_uuid:
            return False
        if prev_gen is not None and cur_gen != prev_gen:
            return False
    return True


def load_cache(database, conn=None):
    """Return the saved Git-drift scan cache if it belongs to this exact database store."""
    path = cache_path(database)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    try:
        if not _identity_matches(data.get("store"), database, conn=conn):
            return None
    except OSError:
        return None
    if not isinstance(data.get("records"), dict):
        return None
    return data


def save_cache(database, payload, conn=None):
    path = cache_path(database)
    data = dict(payload, version=1, store=_store_identity(database, conn=conn))
    with private_files.locked(path):
        private_files.replace(path, json.dumps(data, ensure_ascii=False, sort_keys=True))
    return data


def _update_cached_record(database, ref, updated_at, git_results=None, *, sources_fp=None,
                          source_index=None, complete_checked_at=None, clear_complete=False, drop=False, conn=None):
    path = cache_path(database)
    try:
        with private_files.locked(path, timeout=2):
            current = load_cache(database, conn=conn)
            if current is None:
                if drop or git_results is None:
                    return
                current = {
                    "version": 1,
                    "store": _store_identity(database, conn=conn),
                    "checked_at": None,
                    "checked_sources": 0,
                    "skipped_sources": 0,
                    "complete": False,
                    "partial": True,
                    "records": {},
                }
            records = dict(current["records"])
            if drop:
                records.pop(ref, None)
            elif git_results is not None:
                prev = records.get(ref) if isinstance(records.get(ref), dict) else {}
                if source_index is not None and isinstance(prev.get("results"), list):
                    by_idx = {r.get("source_index"): r for r in prev["results"] if isinstance(r, dict)}
                    for r in git_results:
                        by_idx[r.get("source_index")] = r
                    merged_res = [by_idx[k] for k in sorted(k for k in by_idx if k is not None)]
                else:
                    merged_res = list(git_results)
                entry = {
                    "updated_at": updated_at,
                    "sources_fingerprint": sources_fp if sources_fp is not None else prev.get("sources_fingerprint", ""),
                    "results": merged_res,
                }
                if complete_checked_at is not None:
                    entry["complete_checked_at"] = complete_checked_at
                elif not clear_complete and "complete_checked_at" in prev:
                    entry["complete_checked_at"] = prev["complete_checked_at"]
                records[ref] = entry
            current["records"] = records
            private_files.replace(path, json.dumps(current, ensure_ascii=False, sort_keys=True))
    except (OSError, TimeoutError):
        pass


def cached_git_for(ref, record, cache):
    if not cache:
        return None
    entry = cache.get("records", {}).get(ref)
    if not isinstance(entry, dict):
        return None
    fp = sources_fingerprint(record.get("sources") or ())
    if not fp:
        return None
    if "sources_fingerprint" in entry:
        if entry.get("sources_fingerprint") != fp:
            return None
    elif entry.get("updated_at") != record.get("updated_at"):
        return None
    results = entry.get("results")
    return results if isinstance(results, list) else None


def cache_is_stale(cache, *, project=None, now_ts=None, max_age=CACHE_MAX_AGE_SECONDS):
    if not cache:
        return True
    stamps = []
    if isinstance(cache.get("checked_at"), str):
        stamps.append(cache["checked_at"])
    if project and isinstance(cache.get("project_scans"), dict):
        pscan = cache["project_scans"].get(project)
        if isinstance(pscan, dict) and isinstance(pscan.get("checked_at"), str):
            stamps.append(pscan["checked_at"])
    if not stamps:
        return True
    now = datetime.now(timezone.utc) if now_ts is None else datetime.fromtimestamp(now_ts, timezone.utc)
    for raw in stamps:
        try:
            checked = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if (now - checked).total_seconds() < max_age:
                return False
        except (TypeError, ValueError):
            continue
    return True


# ---------------------------------------------------------------------------
# Monotonic audit log and metadata policy / rule mutations
# ---------------------------------------------------------------------------

def _next_freshness_time(conn, previous=None):
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (CLOCK_KEY,)).fetchone()
    clock = row[0] if row and isinstance(row[0], str) else None
    log_stamps = [
        r[0] for r in conn.execute(
            "SELECT substr(key, 15, 27) FROM metadata "
            "WHERE (key >= 'freshness-log:' AND key < 'freshness-log;') "
            "OR (key >= 'freshness-act:' AND key < 'freshness-act;')"
        )
        if isinstance(r[0], str) and r[0]
    ]
    candidates = tuple(v for v in (clock, previous, *log_stamps) if v)
    stamp = next_timestamp(_now_iso(), candidates)
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (CLOCK_KEY, stamp),
    )
    return stamp


def _append_log(conn, entry, *, stamp=None, prefix=LOG_PREFIX):
    if prefix not in (LOG_PREFIX, ACTION_LOG_PREFIX):
        raise ValueError("Unsupported freshness log prefix: " + str(prefix))
    upper = prefix[:-1] + ";"
    at = stamp or _next_freshness_time(conn)
    seq = hashlib.sha256((at + json.dumps(entry, ensure_ascii=False, sort_keys=True)).encode("utf-8")).hexdigest()[:8]
    key = prefix + at + ":" + seq
    record = dict(entry, recorded_at=at)
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, _dumps(record, limit=MAX_LOG_STORED)),
    )
    conn.execute(
        "DELETE FROM metadata WHERE key >= ? AND key < ? AND key NOT IN ("
        "SELECT key FROM metadata WHERE key >= ? AND key < ? ORDER BY key DESC LIMIT ?"
        ")",
        (prefix, upper, prefix, upper, MAX_LOG),
    )


def _put_metadata(conn, key, obj):
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, _dumps(obj)),
    )


def _delete_metadata(conn, key):
    conn.execute("DELETE FROM metadata WHERE key = ?", (key,))


def _actor_label(actor=None, environ=None):
    if actor:
        return _short(actor, 200)
    env = os.environ if environ is None else environ
    for var in ("RICHI_RULES_ACTOR", "RICHI_CHAT_ID", "ANTIGRAVITY_CONVERSATION_ID"):
        val = env.get(var)
        if val:
            if var == "ANTIGRAVITY_CONVERSATION_ID" and not val.startswith("antigravity:"):
                val = "antigravity:" + val
            return _short("".join(ch for ch in val if ord(ch) >= 32), 200)
    return "cli"


def _check_policy_scope_guard(scope, project, checked_project):
    if checked_project is None:
        return
    if scope == "workspace":
        raise _error(
            "Workspace-wide freshness policies cannot be modified when --project-path is set (%s)" % checked_project,
            "project_scope_mismatch",
        )
    if project != checked_project:
        raise _error(
            "Project %s does not match --project-path project %s" % (project, checked_project),
            "project_scope_mismatch",
        )


def _record_exists_and_active(conn, ref):
    family, _, ident = ref.partition(":")
    table = {"entry": "entries", "entity": "entities", "edge": "graph_edges"}.get(family)
    if not table or not _table_exists(conn, table):
        return False
    row = conn.execute("SELECT knowledge_state FROM " + table + " WHERE id = ?", (ident,)).fetchone()
    return bool(row and row[0] != "superseded")


def policy_show(conn, api, *, project=None, as_of=None):
    today = _today_utc(as_of)
    if project is not None:
        project = api.identifier(project, "project")
        api.require_project(conn, project)
    store = load_store(conn)
    effective = effective_workspace_settings(store, project)
    rules = [
        dict(r, waiting_for_arch_index=bool(
            r["match"].get("arch_node_ids") or r["match"].get("arch_zones")
        ))
        for r in store["rules"]
        if project is None or r["scope"] == "workspace" or r["project_id"] == project
    ]
    visible_overrides = []
    for ov in sorted(store["overrides"].values(), key=lambda o: o["ref"]):
        if not _record_exists_and_active(conn, ov["ref"]):
            continue
        if (ov.get("mode", "inherit") == "inherit" and ov.get("ttl_days") is None
                and ov.get("git_trigger") is None and ov.get("snooze_until") is not None):
            try:
                if _parse_date(ov["snooze_until"]) <= today:
                    continue
            except (TypeError, ValueError):
                continue
        pids = freshness_project_ids(conn, ov["ref"])
        if project is not None and pids and project not in pids:
            continue
        visible_overrides.append(dict(ov, project_ids=pids))
    return {
        "project": project,
        "effective": effective,
        "workspace_policy": store["workspace_policy"],
        "project_policy": store["project_policies"].get(project) if project else None,
        "project_policies": dict(store["project_policies"]),
        "rules": rules,
        "overrides": visible_overrides,
        "invalid_policies": store["invalid_policies"],
        "unsupported_policies": store["unsupported_policies"],
    }


def policy_set(conn, api, *, scope="workspace", project=None, code_git_mode=None, code_git_days=None,
               clear_code_git_days=False, external_days=None, hypothesis_days=None, living_days=None,
               mixed_mode=None, notify_threshold=None, notify_on_decision_git_drift=None,
               checked_project=None, actor=None):
    if scope not in ("workspace", "project"):
        raise _error("scope must be workspace or project")
    if type(clear_code_git_days) is not bool:
        raise _error("clear_code_git_days must be a boolean")
    if clear_code_git_days and code_git_days is not None:
        raise _error("Provide either code_git_days or clear_code_git_days, not both")
    if scope == "project":
        if not project:
            raise _error("project scope requires --project ID")
        project = api.identifier(project, "project")
        api.require_project(conn, project)
        if notify_threshold is not None or notify_on_decision_git_drift is not None:
            raise _error("Notification thresholds apply workspace-wide; pass --workspace")
        key = POLICY_PROJECT_PREFIX + project
    else:
        project = None
        key = POLICY_WORKSPACE_KEY
    _check_policy_scope_guard(scope, project, checked_project)

    if not clear_code_git_days and all(v is None for v in (
        code_git_mode, code_git_days, external_days, hypothesis_days,
        living_days, mixed_mode, notify_threshold, notify_on_decision_git_drift,
    )):
        raise _error("Provide at least one policy option to update")

    store = load_store(conn)
    existing = store["workspace_policy"] if scope == "workspace" else store["project_policies"].get(project)
    now = _next_freshness_time(conn, existing["updated_at"] if existing else None)
    record = dict(existing) if existing else {
        "format": FORMAT, "scope": scope, "project_id": project, "defaults": {}, "created_at": now,
    }
    defaults = dict(record.get("defaults") or {})
    if code_git_mode is not None or code_git_days is not None or clear_code_git_days:
        cur = dict(defaults.get("code_git") or (BUILT_IN_DEFAULTS["code_git"] if scope == "workspace" else {}))
        if code_git_mode is not None:
            _validate_mode(code_git_mode, allow_inherit=False)
            cur["mode"] = code_git_mode
        elif "mode" not in cur:
            ws_mode = ((store["workspace_policy"] or {}).get("defaults") or {}).get("code_git", {}).get("mode")
            cur["mode"] = ws_mode or BUILT_IN_DEFAULTS["code_git"]["mode"]
        if code_git_days is not None:
            _validate_ttl(code_git_days, allow_none=False)
            if code_git_mode in ("git_only", "pinned"):
                raise _error("code_git_days cannot be set when code_git_mode is %s" % code_git_mode)
            if cur.get("mode") in (None, "git_only", "pinned"):
                cur["mode"] = "git_and_calendar"
            cur["ttl_days"] = code_git_days
        elif clear_code_git_days or cur.get("mode") in ("git_only", "pinned"):
            if scope == "project":
                cur.pop("ttl_days", None)
            else:
                cur["ttl_days"] = None
        defaults["code_git"] = cur
    if external_days is not None:
        _validate_ttl(external_days, allow_none=False)
        defaults["external"] = {"mode": "calendar", "ttl_days": external_days}
    if hypothesis_days is not None:
        _validate_ttl(hypothesis_days, allow_none=False)
        defaults["hypothesis_quarantine"] = {"mode": "calendar", "ttl_days": hypothesis_days}
    if living_days is not None:
        _validate_ttl(living_days, allow_none=False)
        defaults["living_confirmed"] = {"mode": "calendar", "ttl_days": living_days}
    if mixed_mode is not None:
        if mixed_mode not in MIXED_MODES:
            raise _error("mixed_mode must be one of: " + ", ".join(MIXED_MODES))
        record["mixed_git_and_external"] = mixed_mode
    if notify_threshold is not None:
        if type(notify_threshold) is not int or not 0 <= notify_threshold <= 10000:
            raise _error("notify_threshold must be an integer between 0 and 10000")
        record["notify_threshold"] = notify_threshold
    if notify_on_decision_git_drift is not None:
        if type(notify_on_decision_git_drift) is not bool:
            raise _error("notify_on_decision_git_drift must be a boolean")
        record["notify_on_decision_git_drift"] = notify_on_decision_git_drift

    record["defaults"] = defaults
    record["updated_at"] = now
    record["changed_by"] = _actor_label(actor)
    _validate_stored_policy(key, record)
    _put_metadata(conn, key, record)
    _append_log(conn, {"action": "policy_set", "key": key, "changed_by": record["changed_by"],
                       "before": existing, "after": record}, stamp=now)
    return {"status": "updated" if existing else "created", "policy": record}


def policy_reset(conn, api, *, scope="workspace", project=None, checked_project=None, actor=None):
    if scope not in ("workspace", "project"):
        raise _error("scope must be workspace or project")
    if scope == "project":
        if not project:
            raise _error("project scope requires --project ID")
        project = api.identifier(project, "project")
        api.require_project(conn, project)
        key = POLICY_PROJECT_PREFIX + project
    else:
        project = None
        key = POLICY_WORKSPACE_KEY
    _check_policy_scope_guard(scope, project, checked_project)

    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    existing = _decode_row(key, row[0])[0] if row else None
    who = _actor_label(actor)
    if row is not None:
        now = _next_freshness_time(conn, existing.get("updated_at") if existing else None)
        _delete_metadata(conn, key)
        _append_log(conn, {"action": "policy_reset", "key": key, "changed_by": who,
                           "before": existing, "after": None}, stamp=now)
    return {"status": "reset" if row is not None else "unchanged", "scope": scope, "project": project}


def rule_add(conn, api, rule_id, *, scope="workspace", project=None, mode=None, ttl_days=None,
             path_globs=None, kinds=None, source_types=None, arch_node_ids=None, arch_zones=None,
             git_trigger=None, priority=0, reason=None, checked_project=None, actor=None):
    _validate_rule_id(rule_id)
    if scope not in ("workspace", "project"):
        raise _error("scope must be workspace or project")
    if scope == "project":
        if not project:
            raise _error("project rule requires --project ID")
        project = api.identifier(project, "project")
        api.require_project(conn, project)
    else:
        project = None
    _check_policy_scope_guard(scope, project, checked_project)
    _validate_mode(mode, allow_inherit=False)
    _validate_ttl(ttl_days, allow_none=True)
    if mode in ("pinned", "git_only") and ttl_days is not None:
        raise _error("ttl_days cannot be set when mode is %s" % mode)
    _validate_git_trigger(git_trigger, allow_none=True)
    if type(priority) is not int or not -1000 <= priority <= 1000:
        raise _error("priority must be an integer between -1000 and 1000")

    match = {
        "path_globs": _validate_globs(path_globs),
        "kinds": _validate_str_list(kinds, "kinds", allowed=RULE_KINDS),
        "source_types": _validate_str_list(source_types, "source_types"),
        "arch_node_ids": _validate_str_list(arch_node_ids, "arch_node_ids"),
        "arch_zones": _validate_str_list(arch_zones, "arch_zones"),
    }
    if not any(match.values()):
        raise _error("Provide at least one selector (--path, --kind, --source-type, --arch-node or --arch-zone)")

    store = load_store(conn)
    existing = next((r for r in store["rules"] if r["id"] == rule_id), None)
    if existing is not None and checked_project is not None:
        _check_policy_scope_guard(existing["scope"], existing["project_id"], checked_project)
    if existing is None and len(store["rules"]) >= MAX_RULES:
        raise _error("Workspace reached the limit of %d freshness rules" % MAX_RULES, "limit")

    now = _next_freshness_time(conn, existing["updated_at"] if existing else None)
    rule = {
        "format": FORMAT,
        "id": rule_id,
        "scope": scope,
        "project_id": project,
        "priority": priority,
        "match": match,
        "policy": {"mode": mode, "ttl_days": ttl_days, "git_trigger": git_trigger},
        "reason": _clean_reason(reason, required=False),
        "created_at": existing["created_at"] if existing else now,
        "updated_at": now,
        "changed_by": _actor_label(actor),
    }
    key = RULE_PREFIX + rule_id
    _validate_stored_rule(key, rule)
    _put_metadata(conn, key, rule)
    _append_log(conn, {"action": "rule_add", "key": key, "changed_by": rule["changed_by"],
                       "before": existing, "after": rule}, stamp=now)
    return {"status": "updated" if existing else "created", "rule": rule}


def rule_remove(conn, rule_id, *, expected_updated_at, checked_project=None, actor=None):
    _validate_rule_id(rule_id)
    key = RULE_PREFIX + rule_id
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise _error("Unknown freshness rule: " + rule_id, "not_found")
    data, _, err = _decode_row(key, row[0])
    if data and checked_project is not None:
        _check_policy_scope_guard(data.get("scope", "workspace"), data.get("project_id"), checked_project)
    actual = data.get("updated_at") if data else None
    if err is None and actual != expected_updated_at:
        raise _error("Freshness rule update conflict: expected_updated_at does not match", "conflict")
    now = _next_freshness_time(conn, actual)
    _delete_metadata(conn, key)
    _append_log(conn, {"action": "rule_remove", "key": key, "changed_by": _actor_label(actor),
                       "before": data, "after": None}, stamp=now)
    return {"status": "removed", "id": rule_id}


def _fit_status(response, total_matching, offset, max_chars):
    page = response["items"]
    response["budget"] = {"max_chars": max_chars, "output_chars": 0, "omitted_items": 0}

    def measure():
        consumed = len(response["items"])
        following = offset + consumed
        response["next_offset"] = following if following < total_matching else None
        response["budget"]["omitted_items"] = total_matching - consumed
        response["truncated"] = bool(response["budget"]["omitted_items"])
        for _ in range(6):
            size = len(_render(response))
            if size == response["budget"]["output_chars"]:
                return size
            response["budget"]["output_chars"] = size
        return len(_render(response))

    if page and measure() > max_chars:
        low, high = 0, len(page)
        while low + 1 < high:
            mid = (low + high) // 2
            response["items"] = page[:mid]
            if measure() <= max_chars:
                low = mid
            else:
                high = mid
        response["items"] = page[:low]
    if page and not response["items"]:
        response["oversized"] = {"offset": offset, "ref": page[0]["ref"], "bucket": page[0]["bucket"]}
        following = offset + 1
        response["next_offset"] = following if following < total_matching else None
        response["budget"]["omitted_items"] = total_matching
        response["truncated"] = True
        if len(_render(response)) > max_chars:
            response["invalid_policies"] = []
            response["unsupported_policies"] = []
            if isinstance(response.get("last_git_scan"), dict):
                response["last_git_scan"]["errors"] = []
        response["budget"]["output_chars"] = len(_render(response))
        return response
    measure()
    return response


def _collect_scoped_records(conn, api, project=None, *, include_edges=True):
    """Load bounded entries, entities and graph_edges with canonical freshness project_ids."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in api.SUPPORTED_VERSIONS:
        raise _error("Unsupported database schema version; no migration was attempted")

    def rows(sql, params=()):
        cur = conn.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    entries_sql = "SELECT * FROM entries e WHERE 1=1"
    params = []
    if project is not None:
        api.require_project(conn, project)
        entries_sql += " AND EXISTS (SELECT 1 FROM entry_projects ep WHERE ep.entry_id = e.id AND ep.project_id = ?)"
        params.append(project)
    entries_sql += " ORDER BY e.id LIMIT ?"
    entries = rows(entries_sql, (*params, RECORD_SCAN_LIMIT))

    entry_pids_map = {}
    if _table_exists(conn, "entry_projects"):
        for eid, pid in conn.execute("SELECT entry_id, project_id FROM entry_projects ORDER BY entry_id, project_id"):
            entry_pids_map.setdefault(eid, []).append(pid)

    records = []
    for entry in entries:
        entry["ref"] = "entry:" + entry["id"]
        entry["family"] = "entry"
        entry["project_ids"] = list(entry_pids_map.get(entry["id"], ()))
        records.append(entry)

    if version >= 2:
        raw_edges = rows("SELECT * FROM graph_edges ORDER BY id LIMIT ?", (EDGE_SCAN_LIMIT,))
        used_in_scopes = {}
        tool_usage_scopes = {}
        for edge in raw_edges:
            if edge["knowledge_state"] != "confirmed":
                continue
            srcs = _decode_sources(edge, "edge")
            if not srcs:
                continue
            if edge["kind"] == "used_in" and edge["from_ref"].startswith("entity:") and edge["to_ref"].startswith("project:"):
                used_in_scopes.setdefault(edge["from_ref"], set()).add(edge["to_ref"][8:])
            elif edge["kind"] == "uses_tool" and edge["from_ref"].startswith("entry:") and edge["to_ref"].startswith("entity:"):
                from_eid = edge["from_ref"][6:]
                st_row = conn.execute("SELECT knowledge_state FROM entries WHERE id = ?", (from_eid,)).fetchone()
                if st_row and st_row[0] == "confirmed":
                    for pid in entry_pids_map.get(from_eid, ()):
                        tool_usage_scopes.setdefault(edge["to_ref"], set()).add(pid)

        artifact_scopes = {}
        if _table_exists(conn, "artifact_projects"):
            for ent_id, pid in conn.execute("SELECT entity_id, project_id FROM artifact_projects ORDER BY entity_id, project_id"):
                artifact_scopes.setdefault("entity:" + ent_id, []).append(pid)

        entity_pids_map = {}
        raw_entities = rows("SELECT * FROM entities ORDER BY id LIMIT ?", (RECORD_SCAN_LIMIT,))
        for ent in raw_entities:
            ent_ref = "entity:" + ent["id"]
            kind = ent.get("kind")
            if kind == "artifact":
                pids = sorted(set(artifact_scopes.get(ent_ref, ())))
            elif kind == "tool":
                pids = sorted(used_in_scopes.get(ent_ref, set()) | tool_usage_scopes.get(ent_ref, set()))
            else:
                pids = sorted(used_in_scopes.get(ent_ref, ()))
            entity_pids_map[ent_ref] = pids
            if project is None or project in pids:
                ent["project_ids"] = pids
                ent["ref"] = ent_ref
                ent["family"] = "entity"
                records.append(ent)

        if include_edges:
            def endpoint_pids(ep_ref):
                if not isinstance(ep_ref, str):
                    return ()
                if ep_ref.startswith("project:"):
                    return (ep_ref[8:],)
                if ep_ref.startswith("entry:"):
                    return entry_pids_map.get(ep_ref[6:], ())
                if ep_ref.startswith("entity:"):
                    if ep_ref in entity_pids_map:
                        return entity_pids_map[ep_ref]
                    return freshness_project_ids(conn, ep_ref)
                return ()

            for edge in raw_edges:
                edge_ref = "edge:" + edge["id"]
                pids = sorted(set(endpoint_pids(edge["from_ref"])) | set(endpoint_pids(edge["to_ref"])))
                if project is None or project in pids:
                    edge["project_ids"] = pids
                    edge["ref"] = edge_ref
                    edge["family"] = "edge"
                    edge["title"] = "%s -[%s]-> %s" % (edge["from_ref"], edge["kind"], edge["to_ref"])
                    records.append(edge)

    return records


def _allowed_actions(record, evaluation, family, git_results=None, *, is_tracker_item=False, override=None):
    has_snooze = bool(override and override.get("snooze_until"))
    if family == "entity" and record.get("kind") == "artifact":
        if evaluation["status"] == "exempt":
            return ["pin", "handoff"]
        acts = ["unpin" if evaluation["pinned"] else "pin"]
        if evaluation["status"] in ("stale",):
            acts.append("snooze")
        if evaluation["status"] == "snoozed" or has_snooze:
            acts.append("clear_snooze")
        acts.append("handoff")
        return acts

    status = evaluation["status"]
    if status == "git_drift":
        deleted = (evaluation.get("git_summary") or {}).get("deleted", 0)
        has_legacy_drift = any(
            r.get("source_kind") == "legacy_file" and r.get("status") in ("changed", "deleted")
            for r in (git_results or ())
        )
        actions = ["show_diff"]
        if not deleted and not has_legacy_drift and record.get("sources"):
            if any(isinstance(s, dict) and "git" in s for s in _decode_sources(record, family)):
                actions.append("confirm_reanchor")
        actions.append("handoff")
        return actions
    if status == "git_unverified":
        return ["handoff"]
    if status in ("invalid_date", "future_date"):
        return ["confirm", "handoff"]
    if status == "unverified":
        actions = ["confirm"]
        if evaluation["pinned"]:
            actions.append("unpin")
        elif family in ("entry", "entity"):
            actions.append("pin")
        if has_snooze:
            actions.append("clear_snooze")
        actions.append("handoff")
        return actions
    if status == "stale":
        return ["confirm", "unpin" if evaluation["pinned"] else "pin", "snooze", "handoff"]
    if status == "quarantine_expired":
        actions = ["snooze"]
        if family in ("entry", "entity") and not is_tracker_item:
            actions.append("archive_hypothesis")
        actions.append("handoff")
        return actions
    if status == "snoozed":
        return ["unpin" if evaluation["pinned"] else "pin", "clear_snooze"]
    return ["unpin" if evaluation["pinned"] else "pin"]
