"""Conditional TTL and local Git-drift freshness evaluation (zero LLM tokens).

Policies, group rules, per-record overrides and a bounded audit log live in the
SQLite ``metadata`` table (present in every schema 1..7) so no migration is
required and lexical search / ``tags[]`` stay untouched.

Evaluation is split into two explicit layers:
1. Pure SQLite evaluation (``evaluate_record`` / ``evaluate_records``) with no
   filesystem or Git subprocess I/O, used by ``recall``, ``brief`` and
   ``punisher``.
2. Bounded local Git-drift comparison (``scan_git_drift`` / ``apply_git_checks``)
   against local ``HEAD`` without checkout, fetch, or working-tree mutations,
   cached per database inode in a private ``.freshness.json`` sidecar for the
   map and CLI ``freshness status --check-git``.
"""

from datetime import date, datetime, timedelta, timezone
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

MAX_STORED = 16000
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
WRITING_POLICY_ACTIONS = frozenset({"set", "rule-add", "rule-remove"})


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


def _dumps(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if not _storable(text):
        raise _error("Value contains characters that cannot be encoded as UTF-8")
    if len(text.encode("utf-8")) > MAX_STORED:
        raise _error("Freshness metadata record exceeds %d UTF-8 bytes" % MAX_STORED, "limit")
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


def _glob_to_regex(pattern):
    """Compile a POSIX path glob supporting '*', '?' and '**' segments."""
    out = ["^"]
    index, length = 0, len(pattern)
    while index < length:
        ch = pattern[index]
        if ch == "*":
            if index + 1 < length and pattern[index + 1] == "*":
                if index + 2 < length and pattern[index + 2] == "/":
                    out.append("(?:.*/)?")
                    index += 3
                else:
                    out.append(".*")
                    index += 2
            else:
                out.append("[^/]*")
                index += 1
        elif ch == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(ch))
            index += 1
    out.append(r"\Z")
    return re.compile("".join(out))


def _glob_match(path, pattern):
    return bool(_glob_to_regex(pattern).match(path))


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
    return data


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def load_store(conn):
    """Read all freshness policies, overrides, tracker todos and pending decisions once."""
    workspace_policy = None
    project_policies = {}
    rules = []
    overrides = {}
    invalid_policies = []
    unsupported_policies = []

    if _table_exists(conn, "metadata"):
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
    if _table_exists(conn, "tracker_items"):
        tracker_todos = {
            row[0] for row in conn.execute("SELECT DISTINCT entry_id FROM tracker_items WHERE role = 'todo'")
        }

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


def _inspect_sources(sources):
    """Extract Git paths, external-source flag and unanchored-code hint without repo I/O."""
    from . import git_evidence

    git_paths = []
    has_git_anchor = False
    has_external = False
    has_code_without_anchor = False

    for source in sources:
        ref_str = source.get("reference", "")
        src_type = source.get("type")
        if "git" in source:
            try:
                anchor = git_evidence.validate_anchor(source)["git"]
                has_git_anchor = True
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
                        git_evidence._path(path)
                        has_git_anchor = True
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


def evaluate_record(record, ref, store, *, as_of=None, stale_days_override=None, git_results=None):
    """Evaluate one record deterministically against policies and optional Git check results."""
    today = _today_utc(as_of)
    family = ref.partition(":")[0]
    state = record.get("knowledge_state")
    sources = _decode_sources(record, family)
    source_info = _inspect_sources(sources)
    override = store.get("overrides", {}).get(ref)
    git_summary = _summarize_git_results(git_results)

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

    # 1. Exempt short-circuits
    if state == "superseded":
        return build_result("exempt", "superseded", "exempt", "state:superseded")
    if family == "entry" and record.get("id") in store.get("tracker_todos", ()):
        return build_result("exempt", "tracker_todo", "exempt", "tracker:todo")
    if (family == "entry" and override is None
            and record.get("kind") in HISTORICAL_KINDS
            and record.get("work_state") in HISTORICAL_WORK_STATES
            and record.get("id") not in store.get("pending_decision_entries", ())):
        return build_result("exempt", "historical", "exempt", "state:historical")

    # 2. Links (graph_edges and relations) without explicit override are exempt from calendar TTL,
    #    but still surface invalid/future dates, missing verified_at on confirmed links, and Git drift.
    if family in ("edge", "relation") and override is None:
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

    project_ids = record.get("project_ids") or []
    base_cfg, policy_source, mixed_mode, multi_match = _resolve_project_defaults(store, project_ids, auto_class)
    mode = base_cfg["mode"]
    ttl_days = base_cfg.get("ttl_days")
    git_trigger = base_cfg.get("git_trigger")

    if auto_class == "code_git" and source_info["has_external_sources"] and mixed_mode == "git_and_calendar":
        ext_cfg, _, _, _ = _resolve_project_defaults(store, project_ids, "external")
        mode = "git_and_calendar"
        ttl_days = ext_cfg.get("ttl_days", 90)

    if stale_days_override is not None and auto_class == "living_confirmed":
        ttl_days = stale_days_override
        policy_source = "cli:--stale-days"

    # 4. Group rules (Level 3 workspace, then Level 2 project)
    matched_rules = []
    ws_rules = [r for r in store.get("rules", ()) if r["scope"] == "workspace"]
    proj_rules = [r for r in store.get("rules", ()) if r["scope"] == "project" and r["project_id"] in project_ids]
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
            elif mode in ("calendar", "git_and_calendar") and ttl_days is None:
                ttl_days = BUILT_IN_DEFAULTS["living_confirmed"]["ttl_days"]
            policy_source = "override:" + ref
        if override.get("git_trigger") is not None:
            git_trigger = override["git_trigger"]
        snooze_until_str = override.get("snooze_until")
        snooze_set_at = override.get("snooze_set_at")

    if mode in ("pinned", "git_only"):
        ttl_days = None
    elif ttl_days is None:
        ttl_days = BUILT_IN_DEFAULTS.get(auto_class, BUILT_IN_DEFAULTS["living_confirmed"])["ttl_days"]

    # 6. Parse dates & check priority table (Section 2.4)
    verified_raw = record.get("verified_at")
    verified_date = None
    if verified_raw:
        try:
            verified_date = _parse_date(verified_raw)
        except (TypeError, ValueError, OverflowError):
            return build_result("invalid_date", auto_class, mode, policy_source, ttl_days=ttl_days,
                                needs_recheck=True, recheck_code="invalid_verification_date",
                                git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)

    anchor_date = verified_date
    if anchor_date is None and state == "hypothesis":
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

    if state == "confirmed" and verified_date is None:
        return build_result("unverified", auto_class, mode, policy_source, ttl_days=ttl_days,
                            needs_recheck=True, recheck_code="missing_verified_at",
                            git_trigger=git_trigger, multi_match=multi_match, matched_rules=matched_rules)

    # Active snooze: strictly as_of < snooze_until, unless verified_at moved past snooze_set_at
    if snooze_until_str:
        try:
            snooze_date = _parse_date(snooze_until_str)
            snooze_origin = _parse_date(snooze_set_at) if snooze_set_at else None
            invalidated = (verified_date is not None and snooze_origin is not None and verified_date > snooze_origin)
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

    if mode == "pinned":
        return build_result("pinned", auto_class, mode, policy_source,
                            anchor_date=anchor_date, age_days=age_days,
                            needs_recheck=False, git_trigger=git_trigger,
                            multi_match=multi_match, matched_rules=matched_rules)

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
    if state == "confirmed" and verified_date is None:
        return build_result("unverified", "link", "exempt", "link:default",
                            needs_recheck=True, recheck_code="missing_verified_at")
    return build_result("exempt", "link", "exempt", "link:default",
                        anchor_date=verified_date, age_days=age_days, needs_recheck=False)


def apply_git_checks(evaluation, git_results):
    """Overlay observed Git check results onto an existing SQLite evaluation without re-reading SQLite."""
    summary = _summarize_git_results(git_results)
    if not summary:
        return evaluation
    updated = dict(evaluation, git_summary=summary)
    if evaluation["status"] in ("invalid_date", "future_date"):
        return updated
    if summary["changed"] or summary["deleted"]:
        code = "git_source_deleted" if summary["deleted"] else "git_source_changed"
        updated.update(
            status="git_drift",
            needs_recheck=True,
            recheck_code=code,
            recheck_reason=_recheck_message("git_drift", evaluation["class"], evaluation["age_days"],
                                            evaluation["ttl_days"], evaluation["policy_source"], summary),
        )
    elif summary["unavailable"] or summary["not_checked"]:
        if not evaluation["needs_recheck"]:
            updated.update(
                status="git_unverified",
                needs_recheck=True,
                recheck_code="git_source_unavailable",
                recheck_reason=_recheck_message("git_unverified", evaluation["class"], evaluation["age_days"],
                                                evaluation["ttl_days"], evaluation["policy_source"], summary),
            )
    return updated


def compact_card_view(evaluation):
    """Minimal freshness summary attached to recall and brief cards."""
    view = {
        "status": evaluation["status"],
        "class": evaluation["class"],
        "policy_source": evaluation["policy_source"],
    }
    for key in ("age_days", "ttl_days", "expires_at", "snoozed_until"):
        if evaluation.get(key) is not None:
            view[key] = evaluation[key]
    if evaluation.get("has_external_sources") and evaluation["class"] == "code_git":
        view["has_external_sources"] = True
    return view


# ---------------------------------------------------------------------------
# Private .freshness.json sidecar cache (bound to database [st_dev, st_ino])
# ---------------------------------------------------------------------------

def cache_path(database):
    db = Path(database)
    return db.with_name(db.name + ".freshness.json")


def _store_identity(database):
    info = Path(database).stat()
    return [info.st_dev, info.st_ino]


def load_cache(database):
    """Return the saved Git-drift scan cache if it belongs to this exact database file."""
    path = cache_path(database)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    try:
        if data.get("store") != _store_identity(database):
            return None
    except OSError:
        return None
    if not isinstance(data.get("records"), dict):
        return None
    return data


def save_cache(database, payload):
    path = cache_path(database)
    data = dict(payload, version=1, store=_store_identity(database))
    with private_files.locked(path):
        private_files.replace(path, json.dumps(data, ensure_ascii=False, sort_keys=True))
    return data


def _update_cached_record(database, ref, updated_at, git_results=None, *, drop=False):
    path = cache_path(database)
    try:
        with private_files.locked(path, timeout=2):
            current = load_cache(database)
            if current is None:
                return
            records = dict(current["records"])
            if drop or git_results is None:
                records.pop(ref, None)
            else:
                records[ref] = {"updated_at": updated_at, "results": git_results}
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
    if entry.get("updated_at") != record.get("updated_at"):
        return None
    results = entry.get("results")
    return results if isinstance(results, list) else None


def cache_is_stale(cache, *, now_ts=None, max_age=CACHE_MAX_AGE_SECONDS):
    if not cache or not isinstance(cache.get("checked_at"), str):
        return True
    try:
        checked = datetime.fromisoformat(cache["checked_at"].replace("Z", "+00:00"))
        now = datetime.now(timezone.utc) if now_ts is None else datetime.fromtimestamp(now_ts, timezone.utc)
        return (now - checked).total_seconds() >= max_age
    except (TypeError, ValueError):
        return True
