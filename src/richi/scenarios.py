"""Scenario definitions: workspace/project storage, built-in templates, dry-run plan and change log.

Like standing rules, scenario definitions are not knowledge: recall, search,
discovery and the graph never return them. Each stored definition is one row in
the store's `metadata` table:

* global (workspace-wide): `scenario:global:<id>`
* project-scoped:          `scenario:project:<len(project_id)>:<project_id>:<id>`

Keeping definitions in `metadata` means backups and workspace copies include
them automatically, and older Richi versions ignore them. A row written for a
newer scenario format raises `scenario_format.UnsupportedVersion` and is
reported in `unsupported_scenarios` with `"next": "richi update"` rather than
hiding healthy definitions; a damaged row is reported in `invalid_scenarios`.

Built-in templates ship under `src/richi/scenario_templates/*.json` (synthetic,
read-only). Resolving a scenario ID checks the project scope first, then global,
then built-in templates, so a fresh workspace can run or preview `review` right
away and shadow it later with `scenario copy`.

Every definition change is recorded in `scenario_events` on schema 8+ so the
unified journal shows definition edits alongside run events; on pre-v8 stores
it falls back to `scenario-log:` metadata rows (latest 200), which
`richi migrate` backfills into `scenario_events`.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

from . import agents, rules, scenario_compose, scenario_format, scenario_registry, skill_catalog, templating
from .output import cut_name
from .revisions import recovery_version


PREFIX = "scenario:"
GLOBAL_PREFIX = "scenario:global:"
PROJECT_PREFIX = "scenario:project:"
LOG_PREFIX = "scenario-log:"
CLOCK_KEY = "scenario_clock"
TEMPLATES_DIR = Path(__file__).resolve().parent / "scenario_templates"
MAX_STORED = 300 * 1024
MAX_CHANGE = 300 * 1024
MAX_LOG = 200
MAX_EVENTS = 2000
JOURNAL_TTL_KEY = "scenario_journal_ttl_hours"
_LEGACY_JOURNAL_TTL_KEY = "scenario:journal_ttl_hours"
DEFAULT_JOURNAL_TTL_HOURS = 72
MAX_JOURNAL_TTL_HOURS = 8760
CATEGORIES_KEY = "scenario_categories"
MAX_CUSTOM_CATEGORIES = 50
MAX_CATEGORY_TITLE = 80
MAX_CATEGORY_DESC = 300
MAX_NAMED = 200
MAX_SOURCE = 500
CHANGE_FIELDS = {
    "add": {"action", "scope", "project", "definition", "source"},
    "update": {"action", "id", "scope", "project", "expected_updated_at", "definition", "source"},
    "remove": {"action", "id", "scope", "project", "expected_updated_at"},
}


def _failure(api, message, code, subject=None):
    error = api.MemoryError(message)
    error.code = code
    if subject is not None:
        error.details = {"subject": subject}
    return error


def storage_key(scope, scenario_id, project_id=None):
    if scope == "global":
        return GLOBAL_PREFIX + scenario_id
    if scope == "project" and project_id:
        return "%s%d:%s:%s" % (PROJECT_PREFIX, len(project_id), project_id, scenario_id)
    raise ValueError("scope must be global or project with project_id")


def _parse_key(key):
    """(scope, project_id, scenario_id) from a metadata key, or None."""
    if key.startswith(GLOBAL_PREFIX):
        identifier = key[len(GLOBAL_PREFIX):]
        return ("global", None, identifier) if identifier else None
    if key.startswith(PROJECT_PREFIX):
        rest = key[len(PROJECT_PREFIX):]
        length_str, sep, tail = rest.partition(":")
        if not sep or not length_str.isdigit():
            return None
        length = int(length_str)
        if length < 1 or len(tail) <= length + 1 or tail[length] != ":":
            return None
        project_id = tail[:length]
        identifier = tail[length + 1:]
        return ("project", project_id, identifier) if identifier else None
    return None


def _text_of(raw):
    if isinstance(raw, bytes):
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return raw if isinstance(raw, str) else None


def _valid_version(value):
    return isinstance(value, str) and 1 <= len(value) <= 64 and "\n" not in value and "\r" not in value


def _stored_version(raw):
    text = _text_of(raw)
    if text is not None and len(text.encode("utf-8")) <= MAX_STORED:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and _valid_version(parsed.get("updated_at")):
                return parsed["updated_at"]
        except (ValueError, TypeError, RecursionError):
            pass
    return recovery_version(raw)


def stored_definition_preview(raw):
    """Best-effort raw `definition` dict from a stored `metadata` value for read-only/import preview."""
    text = _text_of(raw)
    if text is not None and len(text.encode("utf-8")) <= MAX_STORED:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("definition"), dict):
                return parsed["definition"]
        except (ValueError, TypeError, RecursionError):
            pass
    return None


def _optional_utf8_text(value, name):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("stored scenario %s must be text" % name)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("stored scenario %s is not UTF-8 text" % name) from exc
    return value


def _decode(key, raw):
    """Decode one stored scenario row. Raises UnsupportedVersion or ValueError."""
    text = _text_of(raw)
    if text is None:
        raise ValueError("stored scenario is not UTF-8 text")
    parsed_key = _parse_key(key)
    if parsed_key is None:
        raise ValueError("stored scenario key is malformed")
    key_scope, key_project, key_id = parsed_key
    record = scenario_format.parse(text, max_bytes=MAX_STORED, what="stored scenario")
    if record.get("id") != key_id or record.get("scope") != key_scope or record.get("project_id") != key_project:
        raise ValueError("stored scenario scope or ID does not match its key")
    raw_def = record.get("definition")
    if not isinstance(raw_def, dict):
        raise ValueError("stored scenario is missing its definition")
    definition = scenario_format.normalize(raw_def)
    if definition["id"] != key_id:
        raise ValueError("stored scenario definition ID does not match its key")
    version = record.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("stored scenario version must be a positive integer")
    created_at, updated_at = record.get("created_at"), record.get("updated_at")
    if not _valid_version(created_at) or not _valid_version(updated_at):
        raise ValueError("stored scenario is missing timestamps")
    return {
        "id": key_id,
        "scope": key_scope,
        "project_id": key_project,
        "version": version,
        "sha256": scenario_format.digest(definition),
        "definition": definition,
        "source": _optional_utf8_text(record.get("source"), "source"),
        "changed_by": _optional_utf8_text(record.get("changed_by"), "changed_by"),
        "changed_by_agent": _optional_utf8_text(record.get("changed_by_agent"), "changed_by_agent"),
        "created_at": _optional_utf8_text(created_at, "created_at"),
        "updated_at": _optional_utf8_text(updated_at, "updated_at"),
    }


def _summary(record):
    definition = record["definition"]
    return {
        "id": record["id"],
        "title": definition["title"],
        "description": definition.get("description", ""),
        "when_to_use": definition.get("when_to_use", ""),
        "category": definition.get("category"),
        "tags": definition.get("tags", []),
        "scope": record["scope"],
        "project_id": record["project_id"],
        "version": record["version"],
        "sha256": record["sha256"],
        "steps": len(definition["steps"]),
        "inputs": list((definition.get("inputs") or {}).keys()),
        "updated_at": record.get("updated_at"),
    }


def _matches_category(record, category):
    if category in (None, "all"):
        return True
    cat = record["definition"].get("category") or ""
    if category == "uncategorized":
        return not cat
    return cat == category


# ---------------------------------------------------------------- categories


_CATEGORY_ENTRY_KEYS = frozenset({"id", "title", "description", "updated_at"})


def _parse_category_entry(raw_item, seen, *, strict=False):
    if not isinstance(raw_item, dict):
        return None
    if strict and (set(raw_item) - _CATEGORY_ENTRY_KEYS):
        return None
    cid = raw_item.get("id")
    raw_title = raw_item.get("title")
    raw_desc = raw_item.get("description", "")
    updated_at = raw_item.get("updated_at")
    if strict and updated_at is not None and not _valid_version(updated_at):
        return None
    if (
        not isinstance(cid, str)
        or cid in seen
        or cid in scenario_registry.RESERVED_CATEGORY_IDS
        or not scenario_format.CATEGORY_ID.fullmatch(cid)
        or not isinstance(raw_title, str)
        or not isinstance(raw_desc, str)
    ):
        return None
    try:
        title = scenario_format._line(raw_title, "Category title", limit=MAX_CATEGORY_TITLE, empty=False, strict_format=True).strip()
        desc = scenario_format._line(raw_desc, "Category description", limit=MAX_CATEGORY_DESC, empty=True, strict_format=True).strip()
    except scenario_format.FormatError:
        return None
    if not title:
        return None
    seen.add(cid)
    return {
        "id": cid,
        "title": title,
        "description": desc,
        "updated_at": updated_at if _valid_version(updated_at) else None,
    }


def custom_categories(conn):
    """Return validated workspace-defined custom scenario categories sorted by title."""
    row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (CATEGORIES_KEY,)).fetchone()
    if row is None:
        return []
    text = _text_of(row[0])
    if text is None or len(text.encode("utf-8")) > MAX_STORED:
        return []
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return []
    if not isinstance(parsed, list):
        return []
    seen = set()
    items = []
    for raw_item in parsed:
        entry = _parse_category_entry(raw_item, seen)
        if entry is not None:
            items.append(entry)
    items.sort(key=lambda item: (item["title"].lower(), item["id"]))
    return items[:MAX_CUSTOM_CATEGORIES]


def _load_categories_strict(conn, api):
    """Load custom categories for mutation, failing closed if stored metadata is corrupt or newer."""
    row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (CATEGORIES_KEY,)).fetchone()
    if row is None:
        return []
    text = _text_of(row[0])
    if text is None or len(text.encode("utf-8")) > MAX_STORED:
        raise _failure(api, "Stored scenario categories are unreadable or exceed size limit; run richi check", "invalid_stored")
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError, RecursionError) as exc:
        raise _failure(api, "Stored scenario categories are malformed JSON; run richi scenario category list or richi update", "invalid_stored") from exc
    if not isinstance(parsed, list) or len(parsed) > MAX_CUSTOM_CATEGORIES:
        raise _failure(api, "Stored scenario categories use an unsupported or oversized format; run richi update", "invalid_stored")
    seen = set()
    items = []
    for raw_item in parsed:
        entry = _parse_category_entry(raw_item, seen, strict=True)
        if entry is None:
            raise _failure(api, "Stored scenario categories contain an invalid or newer entry; run richi scenario category list or richi update", "invalid_stored")
        items.append(entry)
    items.sort(key=lambda item: (item["title"].lower(), item["id"]))
    return items


def _categories_problem(conn):
    row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (CATEGORIES_KEY,)).fetchone()
    if row is None:
        return None
    text = _text_of(row[0])
    if text is None or len(text.encode("utf-8")) > MAX_STORED:
        return "Stored scenario categories are unreadable or exceed size limit"
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return "Stored scenario categories contain malformed JSON"
    if not isinstance(parsed, list) or len(parsed) > MAX_CUSTOM_CATEGORIES:
        return "Stored scenario categories use an unsupported or oversized format"
    seen = set()
    for raw_item in parsed:
        if _parse_category_entry(raw_item, seen, strict=True) is None:
            return "Stored scenario categories contain an invalid or newer entry"
    return None


def categories_catalog(conn):
    res = {
        "view": "scenario-categories",
        "builtin_categories": [dict(item) for item in scenario_registry.BUILTIN_CATEGORIES],
        "custom_categories": custom_categories(conn),
    }
    problem = _categories_problem(conn)
    if problem:
        res["categories_problem"] = problem
    return res


def _clean_category_text(value, field_name, limit, *, empty, api):
    try:
        cleaned = scenario_format._line(value, field_name, limit=limit, empty=empty, strict_format=True)
    except scenario_format.FormatError as exc:
        raise _failure(api, str(exc), "invalid_request") from exc
    return cleaned.strip()


def save_category(conn, api, category_id, *, title=None, description=None, mode="upsert"):
    """Create or update a workspace custom scenario category in metadata."""
    if not isinstance(category_id, str) or not category_id.strip():
        raise _failure(api, scenario_format.CATEGORY_ID_HELP, "invalid_request")
    cid = category_id.strip()
    if cid in scenario_registry.RESERVED_CATEGORY_IDS:
        raise _failure(api, "Category %r is reserved and cannot be redefined" % cid, "invalid_request")
    if not scenario_format.CATEGORY_ID.fullmatch(cid):
        raise _failure(api, scenario_format.CATEGORY_ID_HELP, "invalid_request")

    items = _load_categories_strict(conn, api)
    by_id = {item["id"]: item for item in items}
    existing = by_id.get(cid)
    if mode == "add" and existing is not None:
        raise _failure(api, "Category %s already exists" % cid, "conflict")
    if mode == "update" and existing is None:
        raise api.NotFoundError("Unknown custom category: " + cid)

    if existing is None:
        if title is None:
            raise _failure(api, "Category title is required", "invalid_request")
        if len(by_id) >= MAX_CUSTOM_CATEGORIES:
            raise _failure(api, "At most %d custom categories are allowed" % MAX_CUSTOM_CATEGORIES, "limit")
        next_title = _clean_category_text(title, "title", MAX_CATEGORY_TITLE, empty=False, api=api)
        next_desc = (
            _clean_category_text(description, "description", MAX_CATEGORY_DESC, empty=True, api=api)
            if description is not None else ""
        )
    else:
        if title is None and description is None:
            raise _failure(api, "Pass --title and/or --description to update a category", "usage_error")
        next_title = (
            _clean_category_text(title, "title", MAX_CATEGORY_TITLE, empty=False, api=api)
            if title is not None else existing["title"]
        )
        next_desc = (
            _clean_category_text(description, "description", MAX_CATEGORY_DESC, empty=True, api=api)
            if description is not None else existing["description"]
        )
        if next_title == existing["title"] and next_desc == existing["description"]:
            return {"status": "unchanged", "category": existing, "custom_categories": items}

    now_iso = _current_utc_iso(api)
    entry = {"id": cid, "title": next_title, "description": next_desc, "updated_at": now_iso}
    by_id[cid] = entry
    updated = sorted(by_id.values(), key=lambda item: (item["title"].lower(), item["id"]))
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (CATEGORIES_KEY, json.dumps(updated, ensure_ascii=False, separators=(",", ":"))),
    )
    return {"status": "created" if existing is None else "updated", "category": entry, "custom_categories": updated}


def remove_category(conn, api, category_id, *, clear_scenarios=False, author=None):
    """Remove a workspace custom scenario category, optionally detaching stored scenarios."""
    if not isinstance(category_id, str) or not category_id.strip():
        raise _failure(api, scenario_format.CATEGORY_ID_HELP, "invalid_request")
    cid = category_id.strip()
    if cid in scenario_registry.RESERVED_CATEGORY_IDS:
        raise _failure(api, "Built-in category %r cannot be removed" % cid, "invalid_request")
    if not scenario_format.CATEGORY_ID.fullmatch(cid):
        raise _failure(api, scenario_format.CATEGORY_ID_HELP, "invalid_request")

    items = _load_categories_strict(conn, api)
    if not any(item["id"] == cid for item in items):
        raise api.NotFoundError("Unknown custom category: " + cid)
    stored, invalid, unsupported = scan(conn)
    matching = [item for item in stored if item["definition"].get("category") == cid]
    if clear_scenarios and (invalid or unsupported):
        raise _failure(
            api,
            "Cannot clear category from scenarios while invalid or unsupported scenario records exist; run richi scenario list",
            "invalid_stored",
        )
    remaining = [item for item in items if item["id"] != cid]
    if remaining:
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (CATEGORIES_KEY, json.dumps(remaining, ensure_ascii=False, separators=(",", ":"))),
        )
    else:
        conn.execute("DELETE FROM metadata WHERE 1=1 AND key = ?", (CATEGORIES_KEY,))
    cleared = 0
    if clear_scenarios and matching:
        eff_author = author if author is not None else rules.current_author()
        for current in matching:
            new_def = dict(current["definition"])
            new_def.pop("category", None)
            new_def = scenario_format.normalize(new_def)
            key = storage_key(current["scope"], current["id"], current["project_id"])
            at = _change_time(conn, api, previous=current["updated_at"])
            updated = {
                "id": current["id"],
                "scope": current["scope"],
                "project_id": current["project_id"],
                "version": current["version"] + 1,
                "sha256": scenario_format.digest(new_def),
                "definition": new_def,
                "source": current["source"],
                "changed_by": eff_author.by,
                "changed_by_agent": eff_author.agent,
                "created_at": current["created_at"],
                "updated_at": at,
            }
            conn.execute(
                "UPDATE metadata SET value = ? WHERE 1=1 AND key = ?",
                (json.dumps(updated, ensure_ascii=False, separators=(",", ":")), key),
            )
            _record_log(conn, at, "updated", current["scope"], current["project_id"], current["id"], current, updated, eff_author)
            cleared += 1
    referenced = 0 if clear_scenarios else len(matching)
    return {
        "status": "removed",
        "id": cid,
        "referenced_scenarios": referenced,
        "cleared_scenarios": cleared,
        "custom_categories": remaining,
    }


# ---------------------------------------------------------------- built-in templates


def builtin_templates():
    """Built-in synthetic templates shipped with Richi, keyed by template ID."""
    found = {}
    if not TEMPLATES_DIR.is_dir():
        return found
    for path in sorted(TEMPLATES_DIR.glob("*.json")):
        definition = scenario_format.load(path.read_text(encoding="utf-8"))
        found[definition["id"]] = {
            "id": definition["id"],
            "scope": "builtin",
            "project_id": None,
            "version": 1,
            "sha256": scenario_format.digest(definition),
            "definition": definition,
            "source": "builtin:" + path.name,
            "changed_by": None,
            "changed_by_agent": None,
            "created_at": None,
            "updated_at": None,
        }
    return found


def list_templates(*, category=None):
    templates = builtin_templates()
    items = [_summary(item) for item in templates.values() if _matches_category(item, category)]
    return {"view": "scenario-templates", "templates": items}


# ---------------------------------------------------------------- store scan and resolve


def scan(conn):
    """(valid records, invalid reports, unsupported reports) from metadata."""
    rows = conn.execute(
        "SELECT CAST(key AS BLOB), CAST(value AS BLOB) FROM metadata "
        "WHERE 1=1 AND key >= 'scenario:' AND key < 'scenario;' ORDER BY key"
    ).fetchall()
    valid, invalid, unsupported = [], [], []
    for raw_key, raw_value in rows:
        key = _text_of(raw_key)
        if key is None:
            invalid.append({"key": cut_name(repr(raw_key), MAX_NAMED), "updated_at": recovery_version(raw_value),
                            "error": "scenario key is not UTF-8 text"})
            continue
        try:
            valid.append(_decode(key, raw_value))
        except scenario_format.UnsupportedVersion as exc:
            unsupported.append({"key": cut_name(key, MAX_NAMED), "requires": exc.version, "error": str(exc),
                                "updated_at": _stored_version(raw_value), "next": "richi update"})
        except ValueError as exc:
            invalid.append({"key": cut_name(key, MAX_NAMED), "error": str(exc),
                            "updated_at": _stored_version(raw_value)})
    valid.sort(key=lambda item: (item["scope"] != "global", item["project_id"] or "", item["id"]))
    return valid, invalid, unsupported


def _resolution_order(project_id, scope):
    if scope == "project" and not project_id:
        raise ValueError("project scope requires a project ID")
    if scope in ("project", "global", "builtin"):
        return [(scope, project_id if scope == "project" else None)]
    return ([("project", project_id)] if project_id else []) + [("global", None), ("builtin", None)]


def resolve(conn, scenario_id, project_id=None, *, scope=None, include_builtin=True, include_retired_builtin=False):
    """Resolve one scenario by ID: project -> global -> built-in (or exact scope when requested)."""
    if not isinstance(scenario_id, str) or not scenario_format.SCENARIO_ID.fullmatch(scenario_id):
        raise ValueError(scenario_format.SCENARIO_ID_HELP)
    for candidate_scope, candidate_project in _resolution_order(project_id, scope):
        if candidate_scope == "builtin":
            if include_builtin or scope == "builtin":
                found = builtin_templates().get(scenario_id)
                if found is not None:
                    return found
                if include_retired_builtin:
                    retired = scenario_registry.RETIRED_BUILTINS.get(scenario_id)
                    if retired and "legacy_definition" in retired:
                        leg_def = scenario_format.normalize(retired["legacy_definition"])
                        return {
                            "id": scenario_id,
                            "scope": "builtin",
                            "project_id": None,
                            "version": 1,
                            "sha256": scenario_format.digest(leg_def),
                            "definition": leg_def,
                            "retired": True,
                            "hint": retired["hint"],
                        }
                return None
            continue
        key = storage_key(candidate_scope, scenario_id, candidate_project)
        row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (key,)).fetchone()
        if row is not None:
            return _decode(key, row[0])
    return None


def listing(conn, api, workspace=None, *, global_scope=False, project=None, include_builtin=True, category=None):
    if project is not None:
        api.require_project(conn, project)
    valid, invalid, unsupported = scan(conn)
    all_stored_ids = {item["id"] for item in valid}
    if global_scope:
        valid = [item for item in valid if item["scope"] == "global"]
    elif project is not None:
        valid = [item for item in valid if item["scope"] == "project" and item["project_id"] == project]
    if category is not None:
        valid = [item for item in valid if _matches_category(item, category)]
    result = {
        "view": "scenarios",
        "workspace": workspace,
        "scenarios": [_summary(item) for item in valid],
        "custom_categories": custom_categories(conn),
    }
    if include_builtin and not global_scope and project is None:
        result["builtin_templates"] = [
            dict(_summary(item), shadowed=item["id"] in all_stored_ids)
            for item in builtin_templates().values()
            if _matches_category(item, category)
        ]
    if invalid:
        result["invalid_scenarios"] = invalid
    if unsupported:
        result["unsupported_scenarios"] = unsupported
    cat_prob = _categories_problem(conn)
    if cat_prob:
        result["categories_problem"] = cat_prob
    return result


# ---------------------------------------------------------------- skills & dry-run plan


def skill_for(skill_spec, agent_id):
    """Resolved skill name for agent_id from a skill step's params.skill object, or None."""
    per_agent = skill_spec.get("per_agent") or {}
    if agent_id and agent_id in per_agent:
        return per_agent[agent_id]
    return skill_spec.get("default")


def installed_skills(agent_id, settings=None):
    if not agent_id:
        return None
    try:
        reg = agents.registry(entries=settings.entries if settings else None)
        target = [item for item in reg if item.id == agent_id]
        if not target:
            return None
        data = skill_catalog.catalog(registry=target)
    except Exception:
        return None
    totals = data.get("totals")
    if not isinstance(totals, dict) or agent_id not in totals:
        return None
    return {
        item.get("name")
        for item in data.get("skills") or []
        if isinstance(item, dict) and item.get("name") and agent_id in (item.get("agents") or [])
    }


_installed_skills = installed_skills


def _resolve_agent(explicit_agent, settings=None):
    entries = settings.entries if settings else None
    if explicit_agent is not None:
        return explicit_agent
    return agents.detect(entries=entries)


def expand(conn, definition, *, project_id=None, parent_scope=None, eval_case=None):
    """Expand nested `type: 'scenario'` building blocks against the workspace/project store."""
    return scenario_compose.expand_definition(
        definition,
        lambda sid, scope=None: resolve(conn, sid, project_id, scope=scope, include_retired_builtin=True),
        parent_scope=parent_scope,
        project_id=project_id,
        eval_case=eval_case,
    )


def show(conn, api, scenario_id, *, project_id=None, scope=None, agent=None, settings=None):
    if project_id is not None:
        api.require_project(conn, project_id)
    settings = settings if settings is not None else agents.read_settings()
    try:
        record = resolve(conn, scenario_id, project_id, scope=scope)
    except scenario_format.UnsupportedVersion as exc:
        raise _failure(api, str(exc), "unsupported_scenario") from exc
    except ValueError as exc:
        raise _failure(api, str(exc), "invalid_scenario") from exc
    if record is None:
        raise api.NotFoundError(scenario_registry.unknown_scenario_message(scenario_id))
    detected = _resolve_agent(agent, settings)
    installed_by_agent = {}

    def _get_installed(target_agent):
        if target_agent not in installed_by_agent:
            installed_by_agent[target_agent] = _installed_skills(target_agent, settings)
        return installed_by_agent[target_agent]

    resolved_skills = {}
    missing_skills = []
    for step in record["definition"]["steps"]:
        if step["type"] == "skill":
            _, pinned_agent = scenario_format.executor(step)
            target_agent = pinned_agent or detected
            chosen = skill_for(step["params"]["skill"], target_agent)
            resolved_skills[step["id"]] = chosen
            if target_agent and chosen:
                installed = _get_installed(target_agent)
                if installed is not None and chosen not in installed:
                    missing_skills.append({"step": step["id"], "agent": target_agent, "skill": chosen})
    ref_blocks, missing_blocks = scenario_compose.inspect_references(
        record["definition"],
        lambda sid, scope=None: resolve(conn, sid, project_id, scope=scope, include_retired_builtin=True),
    )
    result = dict(record)
    result["view"] = "scenario"
    result["agent"] = detected
    if resolved_skills:
        result["resolved_skills"] = resolved_skills
    if missing_skills:
        result["missing_skills"] = missing_skills
    if ref_blocks or missing_blocks:
        result["referenced_scenarios"] = ref_blocks
        result["missing_scenarios"] = missing_blocks
    return result


def parse_input_options(definition, raw_pairs=None, inputs_json=None):
    """Parse --input key=value strings and/or --inputs-json values according to definition['inputs']."""
    specs = definition.get("inputs") or {}
    provided = {}
    if inputs_json is not None:
        if not isinstance(inputs_json, dict):
            raise scenario_format.FormatError("inputs JSON must be an object", "inputs")
        for key, val in inputs_json.items():
            if key not in specs:
                raise scenario_format.FormatError("unknown input " + str(key), "inputs." + str(key))
            provided[key] = scenario_format.check_input(key, specs[key], val)
    for pair in raw_pairs or ():
        if "=" not in pair:
            raise scenario_format.FormatError("input must have the form KEY=VALUE: " + pair, "inputs")
        key, raw_value = pair.split("=", 1)
        if key not in specs:
            raise scenario_format.FormatError("unknown input " + key, "inputs." + key)
        provided[key] = _coerce_cli_input(key, specs[key], raw_value)
    return provided


def _coerce_cli_input(name, spec, raw):
    kind = spec["type"]
    if kind in ("string", "text", "secret", "select"):
        return scenario_format.check_input(name, spec, raw)
    if kind == "boolean":
        low = raw.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
        raise scenario_format.FormatError("must be true or false", "inputs." + name)
    if kind == "number":
        cleaned = raw.strip()
        try:
            if "." in cleaned or "e" in cleaned.lower():
                val = float(cleaned)
            else:
                digits = cleaned.lstrip("+-")
                if not digits or len(digits) > scenario_format.MAX_DIGITS:
                    raise scenario_format.FormatError(
                        "number is longer than %d digits" % scenario_format.MAX_DIGITS, "inputs." + name
                    )
                val = int(cleaned)
        except ValueError as exc:
            raise scenario_format.FormatError("must be a number", "inputs." + name) from exc
        return scenario_format.check_input(name, spec, val)
    if kind == "multiselect":
        items = [part.strip() for part in raw.split(",") if part.strip()] if raw.strip() else []
        return scenario_format.check_input(name, spec, items)
    raise scenario_format.FormatError("unsupported input type " + kind, "inputs." + name)


def resolve_inputs(definition, provided):
    """(resolved_values, redacted_values, missing_required, secret_names)."""
    specs = definition.get("inputs") or {}
    values, redacted, missing = {}, {}, []
    secrets = {name for name, spec in specs.items() if spec["type"] == "secret"}
    for name, spec in specs.items():
        if name in provided:
            val = scenario_format.check_input(name, spec, provided[name])
            if spec.get("required") and (
                (val == "" and spec.get("default") != "")
                or (val == [] and spec.get("default") != [])
            ):
                missing.append(name)
            values[name] = val
            if name in secrets:
                redacted[name] = "<secret>" if val else ""
            else:
                redacted[name] = val
        elif "default" in spec:
            values[name] = spec["default"]
            redacted[name] = spec["default"]
        elif spec.get("required"):
            missing.append(name)
    return values, redacted, missing, secrets


def _topological_steps(steps):
    by_id = {step["id"]: step for step in steps}
    in_degree = {step["id"]: len(step["needs"]) for step in steps}
    children = {step["id"]: [] for step in steps}
    for step in steps:
        for need in step["needs"]:
            children[need].append(step["id"])
    ready = [step["id"] for step in steps if in_degree[step["id"]] == 0]
    order = []
    while ready:
        current = ready.pop(0)
        order.append(by_id[current])
        for nxt in children[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
    return order


def memory_record_warnings(steps):
    """Report where run logs could enter durable knowledge in a scenario plan."""
    types = {step["id"]: step["type"] for step in steps}
    warnings = []
    for step in steps:
        if step["type"] != "memory.record":
            continue
        if step["params"].get("entry_id"):
            warnings.append(f"{step['id']} supplies entry_id. A matching existing entry appends this run's text. "
                            "For a revision, read the full entry and use expected_updated_at.")
        paths = templating.parse_template(step["params"]["summary"]).paths()
        for path in paths:
            parts = path.parts
            if (len(parts) == 3 and parts[0] == "steps" and parts[2] == "summary"
                    and types.get(parts[1]) not in ("gate", "checklist")):
                warnings.append(f"{step['id']} stores the step report {path.text}. "
                                "Use a dedicated data field for the finding, its evidence and scope.")
                break
    return warnings


def plan(conn, api, scenario_id, *, project_id=None, project_path=None, scope=None, agent=None,
         raw_inputs=None, inputs_json=None, secrets_runtime=None, settings=None):
    """Dry-run preview: resolve skills, inputs, run_title and step plan without writing."""
    if project_id is not None:
        api.require_project(conn, project_id)
    settings = settings if settings is not None else agents.read_settings()
    try:
        record = resolve(conn, scenario_id, project_id, scope=scope)
    except scenario_format.UnsupportedVersion as exc:
        raise _failure(api, str(exc), "unsupported_scenario") from exc
    except ValueError as exc:
        raise _failure(api, str(exc), "invalid_scenario") from exc
    if record is None:
        raise api.NotFoundError(scenario_registry.unknown_scenario_message(scenario_id))
    raw_definition = record["definition"]
    try:
        definition = expand(conn, raw_definition, project_id=project_id, parent_scope=record["scope"])
    except LookupError as exc:
        raise api.NotFoundError(str(exc)) from exc
    except scenario_format.UnsupportedVersion as exc:
        raise _failure(api, str(exc), "unsupported_scenario") from exc
    except (scenario_format.FormatError, ValueError) as exc:
        raise _failure(api, str(exc), "invalid_scenario") from exc
    try:
        provided = parse_input_options(definition, raw_inputs, inputs_json)
        if secrets_runtime:
            specs = definition.get("inputs") or {}
            secret_names = {name for name, s in specs.items() if s["type"] == "secret"}
            for key, val in secrets_runtime.items():
                if key not in secret_names:
                    raise _failure(api, "Unknown secret input: " + str(key), "invalid_input")
                provided[key] = scenario_format.check_input(key, specs[key], val)
        values, redacted, missing, secrets = resolve_inputs(definition, provided)
    except scenario_format.FormatError as exc:
        raise _failure(api, str(exc), "invalid_input") from exc
    detected = _resolve_agent(agent, settings)
    installed_by_agent = {}

    def _get_installed(target_agent):
        if target_agent not in installed_by_agent:
            installed_by_agent[target_agent] = _installed_skills(target_agent, settings)
        return installed_by_agent[target_agent]

    now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    preview_inputs = {k: v for k, v in values.items() if k not in secrets}
    context = {
        "inputs": preview_inputs,
        "steps": {},
        "run": {"id": "<preview>"},
        "project": {"path": str(project_path) if project_path else "<project-path>"},
        "agent": {"id": detected or "<agent>"},
        "now": {"date": now_date},
    }
    binding_errors = scenario_compose.preview_binding_errors(definition, context)
    warnings = list(binding_errors) + memory_record_warnings(definition["steps"])
    run_title = definition["title"]
    if "run_title" in definition:
        try:
            run_title = templating.render(templating.parse_template(definition["run_title"]), context)
        except templating.Unresolved:
            run_title = definition["run_title"]
        except ValueError as exc:
            run_title = definition["run_title"]
            warnings.append("run_title: " + str(exc))

    planned_steps = []
    for step in _topological_steps(definition["steps"]):
        role, pinned_agent = scenario_format.executor(step)
        entry = {
            "id": step["id"],
            "type": step["type"],
            "title": step.get("title", step["id"]),
            "needs": step["needs"],
            "executor": {"role": role, "agent": pinned_agent},
        }
        if "if" in step:
            entry["if"] = step["if"]
        if "matrix" in step:
            try:
                combos = scenario_format.expand_matrix(step, context)
                entry["matrix_instances"] = combos
            except (templating.Unresolved, ValueError) as exc:
                entry["matrix_pending"] = str(exc)
        if step["type"] == "skill":
            target_agent = pinned_agent or detected
            chosen = skill_for(step["params"]["skill"], target_agent)
            entry["skill"] = chosen
            if target_agent:
                if chosen is None:
                    warnings.append("No skill configured for agent %s (step %s)" % (target_agent, step["id"]))
                else:
                    installed = _get_installed(target_agent)
                    if installed is not None and chosen not in installed:
                        warnings.append("Agent %s does not have skill %s (step %s)" % (target_agent, chosen, step["id"]))
        if step.get("hints"):
            entry["hints"] = step["hints"]
        if step.get("_block_parent"):
            entry["block_parent"] = step["_block_parent"]
        if step.get("_block_source"):
            entry["block_source"] = step["_block_source"]
        if step.get("outputs"):
            entry["outputs"] = step["outputs"]
        if step.get("checks"):
            entry["checks"] = step["checks"]
        planned_steps.append(entry)
    missing_project = project_id is None and scenario_registry.requires_project(definition)
    if missing_project:
        warnings.append(
            "Scenario uses project-bound checks and requires --project or --project-path to run"
        )

    return {
        "view": "scenario-plan",
        "scenario": _summary(record),
        "agent": detected,
        "run_title": run_title,
        "inputs": redacted,
        "missing_required_inputs": missing,
        "ready_to_run": not missing and not missing_project and not binding_errors,
        "steps": planned_steps,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- writes and change log


def _change_time(conn, api, previous=None):
    row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (CLOCK_KEY,)).fetchone()
    log_times = conn.execute(
        "SELECT CAST(substr(key, 14, 27) AS BLOB) FROM metadata WHERE key >= 'scenario-log:' AND key < 'scenario-log;'"
    )
    at = api.next_updated_at(_text_of(row[0]) if row else None, previous, *(_text_of(raw) for raw, in log_times))
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (CLOCK_KEY, at),
    )
    return at


def _has_events_table(conn):
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scenario_events'").fetchone()
    return row is not None


def _has_runs_table(conn):
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scenario_runs'").fetchone()
    return row is not None


def _parse_iso_utc(raw):
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def journal_ttl_hours(conn):
    """Return configured journal auto-retention in hours (0 disables time expiry; default 72h)."""
    row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (JOURNAL_TTL_KEY,)).fetchone()
    if row is None:
        row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (_LEGACY_JOURNAL_TTL_KEY,)).fetchone()
    if row is None:
        return DEFAULT_JOURNAL_TTL_HOURS
    raw = _text_of(row[0])
    if raw is None:
        return DEFAULT_JOURNAL_TTL_HOURS
    raw = raw.strip()
    if raw.isascii() and raw.isdigit():
        val = int(raw)
        if 0 <= val <= MAX_JOURNAL_TTL_HOURS:
            return val
    return DEFAULT_JOURNAL_TTL_HOURS


def _delete_events_before(conn, cutoff_dt, where_clauses=(), where_params=()):
    """Delete scenario_events strictly older than cutoff_dt (offset & microsecond exact)."""
    clauses = ["julianday(at) <= julianday(?) + 0.00002", *where_clauses]
    cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    cand_rows = conn.execute(
        "SELECT id, at FROM scenario_events WHERE " + " AND ".join(clauses),
        [cutoff_iso, *where_params],
    ).fetchall()
    to_delete = []
    for ev_id, ev_at in cand_rows:
        parsed = _parse_iso_utc(ev_at)
        if parsed is not None and parsed < cutoff_dt:
            to_delete.append(ev_id)
    deleted = 0
    for idx in range(0, len(to_delete), 500):
        chunk = to_delete[idx:idx + 500]
        ph = ",".join("?" for _ in chunk)
        cur = conn.execute("DELETE FROM scenario_events WHERE id IN (" + ph + ")", chunk)
        deleted += max(0, cur.rowcount or 0)
    return deleted


def auto_prune_events(conn, now_iso=None):
    """Prune expired finished-run journal rows by TTL and MAX_EVENTS while preserving active runs."""
    if not _has_events_table(conn):
        return 0
    has_runs = _has_runs_table(conn)
    active_clause = (
        "(run_id IS NULL OR run_id NOT IN ("
        "SELECT id FROM scenario_runs WHERE status IN ('running', 'waiting', 'paused')"
        "))"
        if has_runs else ""
    )
    active_guard = (" AND " + active_clause) if active_clause else ""
    deleted = 0
    ttl = journal_ttl_hours(conn)
    if ttl > 0 and now_iso:
        anchor_dt = _parse_iso_utc(now_iso)
        if anchor_dt is not None:
            deleted += _delete_events_before(
                conn,
                anchor_dt - timedelta(hours=ttl),
                where_clauses=(active_clause,) if active_clause else (),
            )
    span = conn.execute("SELECT max(id) - min(id) FROM scenario_events").fetchone()[0]
    if (span or 0) >= MAX_EVENTS:
        cur = conn.execute(
            "DELETE FROM scenario_events WHERE 1=1" + active_guard + " AND id NOT IN ("
            "SELECT id FROM scenario_events WHERE 1=1" + active_guard + " ORDER BY id DESC LIMIT ?"
            ")",
            (MAX_EVENTS,),
        )
        deleted += max(0, cur.rowcount or 0)
    return deleted


def _current_utc_iso(api):
    now_fn = getattr(api, "now_iso", None)
    if callable(now_fn):
        return now_fn()
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def set_journal_ttl(conn, api, ttl_hours):
    """Persist automatic journal retention TTL in hours (0 disables time expiry; 1..8760 enables it)."""
    if not isinstance(ttl_hours, int) or isinstance(ttl_hours, bool) or not 0 <= ttl_hours <= MAX_JOURNAL_TTL_HOURS:
        raise _failure(
            api,
            "ttl_hours must be 0 (off) or an integer from 1 to %d" % MAX_JOURNAL_TTL_HOURS,
            "invalid_request",
        )
    conn.execute("DELETE FROM metadata WHERE 1=1 AND key = ?", (_LEGACY_JOURNAL_TTL_KEY,))
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (JOURNAL_TTL_KEY, str(ttl_hours)),
    )
    pruned = auto_prune_events(conn, _current_utc_iso(api)) if ttl_hours > 0 else 0
    return {"status": "updated", "ttl_hours": ttl_hours, "pruned": pruned}


def prune_log(conn, api, *, older_than_hours=None, run_id=None, scenario_id=None):
    """Manually clear scenario journal events (all finished or older than N hours), preserving active runs."""
    if older_than_hours is not None:
        if (
            not isinstance(older_than_hours, int)
            or isinstance(older_than_hours, bool)
            or not 1 <= older_than_hours <= MAX_JOURNAL_TTL_HOURS
        ):
            raise _failure(
                api,
                "older_than_hours must be an integer from 1 to %d" % MAX_JOURNAL_TTL_HOURS,
                "invalid_request",
            )
    if run_id is not None:
        if not isinstance(run_id, str) or not run_id.strip() or len(run_id.strip()) > 200:
            raise _failure(api, "Invalid run_id", "invalid_request")
        run_id = run_id.strip()
    if scenario_id is not None:
        if not isinstance(scenario_id, str) or not scenario_format.SCENARIO_ID.fullmatch(scenario_id):
            raise _failure(api, "Invalid scenario_id", "invalid_request")

    ttl = journal_ttl_hours(conn)
    if _has_events_table(conn):
        has_runs = _has_runs_table(conn)
        if run_id is not None and has_runs:
            rrow = conn.execute("SELECT status FROM scenario_runs WHERE id = ?", (run_id,)).fetchone()
            if rrow is not None and rrow[0] in ("running", "waiting", "paused"):
                raise _failure(
                    api,
                    "Cannot clear journal of active run %s while status is %s" % (run_id, rrow[0]),
                    "conflict",
                )
            if rrow is None:
                has_ev = conn.execute("SELECT 1 FROM scenario_events WHERE run_id = ? LIMIT 1", (run_id,)).fetchone()
                if has_ev is None:
                    raise api.NotFoundError("Unknown scenario run: " + run_id)

        scope_clauses, scope_params = [], []
        if scenario_id is not None:
            scope_clauses.append("scenario_id = ?")
            scope_params.append(scenario_id)
        if run_id is not None:
            scope_clauses.append("run_id = ?")
            scope_params.append(run_id)

        protected_active = 0
        if has_runs and run_id is None:
            prot_where = "run_id IS NOT NULL AND run_id IN (SELECT id FROM scenario_runs WHERE status IN ('running', 'waiting', 'paused'))"
            if scenario_id is not None:
                prot_where += " AND scenario_id = ?"
                protected_active = conn.execute("SELECT count(*) FROM scenario_events WHERE " + prot_where, (scenario_id,)).fetchone()[0]
            else:
                protected_active = conn.execute("SELECT count(*) FROM scenario_events WHERE " + prot_where).fetchone()[0]

        del_clauses = list(scope_clauses)
        if has_runs:
            del_clauses.append(
                "(run_id IS NULL OR run_id NOT IN (SELECT id FROM scenario_runs WHERE status IN ('running', 'waiting', 'paused')))"
            )
        del_where = (" WHERE " + " AND ".join(del_clauses)) if del_clauses else ""

        if older_than_hours is None:
            cur = conn.execute("DELETE FROM scenario_events" + del_where, scope_params)
            deleted = max(0, cur.rowcount or 0)
        else:
            anchor_dt = _parse_iso_utc(_current_utc_iso(api)) or datetime.now(timezone.utc)
            deleted = _delete_events_before(
                conn,
                anchor_dt - timedelta(hours=older_than_hours),
                where_clauses=del_clauses,
                where_params=scope_params,
            )

        rem_where = (" WHERE " + " AND ".join(scope_clauses)) if scope_clauses else ""
        remaining = conn.execute("SELECT count(*) FROM scenario_events" + rem_where, scope_params).fetchone()[0]
        return {
            "status": "cleared",
            "deleted": deleted,
            "remaining": remaining,
            "protected_active": protected_active,
            "ttl_hours": ttl,
        }

    if run_id is not None:
        raise api.NotFoundError("Unknown scenario run: " + run_id)
    cutoff_dt = None
    if older_than_hours is not None:
        anchor_dt = _parse_iso_utc(_current_utc_iso(api)) or datetime.now(timezone.utc)
        cutoff_dt = anchor_dt - timedelta(hours=older_than_hours)
    rows = conn.execute(
        "SELECT key, CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key >= 'scenario-log:' AND key < 'scenario-log;'"
    ).fetchall()
    to_delete_keys = []
    kept_matching = 0
    for key, raw in rows:
        text = _text_of(raw)
        entry = None
        if text is not None:
            try:
                entry = json.loads(text)
            except (ValueError, RecursionError):
                entry = None
        if scenario_id is not None and (not isinstance(entry, dict) or entry.get("id") != scenario_id):
            continue
        if cutoff_dt is not None:
            ev_at = entry.get("at") if isinstance(entry, dict) else key[len(LOG_PREFIX):len(LOG_PREFIX) + 27]
            parsed = _parse_iso_utc(ev_at)
            if parsed is None or parsed >= cutoff_dt:
                kept_matching += 1
                continue
        to_delete_keys.append(key)
    for key in to_delete_keys:
        conn.execute("DELETE FROM metadata WHERE 1=1 AND key = ?", (key,))
    return {
        "status": "cleared",
        "deleted": len(to_delete_keys),
        "remaining": kept_matching,
        "protected_active": 0,
        "ttl_hours": ttl,
    }


def _compact_step_diff(before, after):
    """Build a bounded (<2 KiB) step-level diff between two definitions for version history without storing definitions."""
    b_def = (before or {}).get("definition") if isinstance(before, dict) else None
    a_def = (after or {}).get("definition") if isinstance(after, dict) else None
    if not isinstance(b_def, dict) or not isinstance(a_def, dict):
        return None
    b_steps = {s["id"]: s for s in (b_def.get("steps") or ()) if isinstance(s, dict) and "id" in s}
    a_steps = {s["id"]: s for s in (a_def.get("steps") or ()) if isinstance(s, dict) and "id" in s}
    added, removed, changed = [], [], []
    for sid, st in a_steps.items():
        if sid not in b_steps:
            added.append({"id": sid, "title": str(st.get("title") or sid)[:60]})
        elif b_steps[sid] != st:
            changed.append({"id": sid, "title": str(st.get("title") or sid)[:60]})
    for sid, st in b_steps.items():
        if sid not in a_steps:
            removed.append({"id": sid, "title": str(st.get("title") or sid)[:60]})
    out = {}
    if added:
        out["added"] = added[:20]
        if len(added) > 20:
            out["added_more"] = len(added) - 20
    if removed:
        out["removed"] = removed[:20]
        if len(removed) > 20:
            out["removed_more"] = len(removed) - 20
    if changed:
        out["changed"] = changed[:20]
        if len(changed) > 20:
            out["changed_more"] = len(changed) - 20
    return out


def _record_log(conn, at, action, scope, project_id, scenario_id, before, after, author):
    action_name = action if action.startswith("scenario_") else "scenario_" + action
    before_summary = _summary(before) if before else None
    after_summary = _summary(after) if after else None
    step_diff = _compact_step_diff(before, after)
    if _has_events_table(conn):
        detail = {
            "scope": scope,
            "project_id": project_id,
            "before": before_summary,
            "after": after_summary,
        }
        if step_diff:
            detail["step_diff"] = step_diff
        conn.execute(
            "INSERT INTO scenario_events(at, scenario_id, run_id, step_key, action, chat, agent, detail_json) "
            "VALUES (?, ?, NULL, NULL, ?, ?, ?, ?)",
            (at, scenario_id, action_name, author.by, author.agent,
             json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
        )
        auto_prune_events(conn, at)
        return
    scope_key = "global:" + scenario_id if scope == "global" else "project:%d:%s:%s" % (len(project_id), project_id, scenario_id)
    entry = {
        "at": at,
        "id": scenario_id,
        "scope": scope,
        "project_id": project_id,
        "action": action_name,
        "by": author.by,
        "agent": author.agent,
        "before": before_summary,
        "after": after_summary,
    }
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES (?, ?)",
        (LOG_PREFIX + at + ":" + scope_key, json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
    )
    conn.execute(
        "DELETE FROM metadata WHERE 1=1 AND key >= 'scenario-log:' AND key < 'scenario-log;' AND key NOT IN "
        "(SELECT key FROM metadata WHERE 1=1 AND key >= 'scenario-log:' AND key < 'scenario-log;' "
        "ORDER BY key DESC LIMIT ?)",
        (MAX_LOG,),
    )


def log(conn, *, scenario_id=None, run_id=None, entries=20):
    """Unified journal: on schema 8+ reads scenario_events; on earlier schemas reads definition changes."""
    if _has_events_table(conn):
        clauses, params = [], []
        if scenario_id is not None:
            clauses.append("scenario_id = ?")
            params.append(scenario_id)
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            "SELECT id, at, scenario_id, run_id, step_key, action, chat, agent, detail_json "
            "FROM scenario_events" + where + " ORDER BY id DESC LIMIT ?",
            params + [entries + 1],
        ).fetchall()
        more = len(rows) > entries
        found = []
        for row in rows[:entries]:
            try:
                detail = json.loads(row[8]) if row[8] else {}
            except ValueError:
                detail = {}
            found.append({
                "event_id": row[0], "at": row[1], "scenario_id": row[2], "run_id": row[3],
                "step_key": row[4], "action": row[5], "by": row[6], "agent": row[7], "detail": detail,
            })
        total = conn.execute("SELECT count(*) FROM scenario_events" + where, params).fetchone()[0]
        return {
            "view": "scenario-log",
            "source": "events",
            "entries": found,
            "more": more,
            "total": total,
            "ttl_hours": journal_ttl_hours(conn),
        }

    if run_id is not None:
        return {
            "view": "scenario-log",
            "source": "metadata",
            "entries": [],
            "more": False,
            "total": 0,
            "ttl_hours": journal_ttl_hours(conn),
        }
    rows = conn.execute(
        "SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key >= 'scenario-log:' AND key < 'scenario-log;' "
        "ORDER BY key DESC"
    ).fetchall()
    found, total_matched = [], 0
    for (raw,) in rows:
        text = _text_of(raw)
        if text is None:
            continue
        try:
            entry = json.loads(text)
        except (ValueError, RecursionError):
            continue
        if isinstance(entry, dict) and (scenario_id is None or entry.get("id") == scenario_id):
            total_matched += 1
            if len(found) >= entries:
                continue
            action = entry.get("action") or ""
            if action and not action.startswith("scenario_"):
                action = "scenario_" + action
            found.append({
                "event_id": None,
                "at": entry.get("at"),
                "scenario_id": entry.get("id"),
                "run_id": None,
                "step_key": None,
                "action": action,
                "by": entry.get("by"),
                "agent": entry.get("agent"),
                "detail": {
                    "scope": entry.get("scope"),
                    "project_id": entry.get("project_id"),
                    "before": entry.get("before"),
                    "after": entry.get("after"),
                },
            })
    more = total_matched > entries
    return {
        "view": "scenario-log",
        "source": "metadata",
        "entries": found,
        "more": more,
        "kept": MAX_LOG,
        "total": total_matched,
        "ttl_hours": journal_ttl_hours(conn),
    }


def read_json_input(path_arg, api, limit=MAX_CHANGE, *, allow_list=False):
    """Read a bounded JSON object from a file path or '-' (stdin) before acquiring a write lock."""
    try:
        if path_arg == "-":
            buf = getattr(sys.stdin, "buffer", None)
            if buf is not None:
                raw_bytes = buf.read(limit + 1)
            else:
                try:
                    raw_text = sys.stdin.read(limit + 1)
                    raw_bytes = raw_text.encode("utf-8")
                except (UnicodeDecodeError, UnicodeEncodeError) as exc:
                    raise _failure(api, "JSON input must be UTF-8 text", "invalid_json") from exc
        else:
            with Path(path_arg).expanduser().open("rb") as handle:
                raw_bytes = handle.read(limit + 1)
    except OSError as exc:
        raise _failure(api, "Cannot read JSON file: " + str(exc), "usage_error") from exc
    if len(raw_bytes) > limit:
        raise _failure(api, "JSON input is larger than %d bytes" % limit, "limit")
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _failure(api, "JSON input must be UTF-8 text", "invalid_json") from exc
    try:
        data = scenario_format.parse(raw_text, max_bytes=limit, what="JSON input", allow_list=allow_list)
    except scenario_format.FormatError as exc:
        raise _failure(api, str(exc), "invalid_json") from exc
    return data


def _source(value, api):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_SOURCE or "\n" in value or "\r" in value:
        raise _failure(api, "source must be one line of at most %d characters" % MAX_SOURCE, "invalid_scenario")
    return value.strip()


def _binding_targets(variants, caller_project, scope):
    """Return all child definitions a call can resolve to, including project shadows."""
    if caller_project:
        order = _resolution_order(caller_project, scope)
        for key in order:
            if key in variants:
                return {key: variants[key]}
        return {}
    # Global and built-in callers may be launched in any project.
    targets = {key: value for key, value in variants.items()
               if key[0] == "project" and scope in (None, "project")}
    if scope != "project":
        for key in _resolution_order(None, scope):
            if key in variants:
                targets[key] = variants[key]
                break
    return targets


def _validate_block_change(conn, api, scope, project_id, scenario_id, definition):
    """Check outgoing contracts and newly visible secret bindings before committing a change."""
    stored, _, _ = scan(conn)
    catalog = {}
    for rid, rinfo in scenario_registry.RETIRED_BUILTINS.items():
        if "legacy_definition" in rinfo:
            catalog.setdefault(rid, {})[("builtin", None)] = scenario_format.normalize(rinfo["legacy_definition"])
    for rec in [*builtin_templates().values(), *stored]:
        catalog.setdefault(rec["id"], {})[(rec["scope"], rec["project_id"])] = rec["definition"]

    location = (scope, project_id)
    variants = catalog.setdefault(scenario_id, {})
    before = variants.copy()
    if definition is None:
        variants.pop(location, None)
    else:
        variants[location] = definition

    for caller_id, callers in catalog.items():
        for caller_location, caller in callers.items():
            outgoing = caller_id == scenario_id and caller_location == location
            for step in caller["steps"]:
                if step["type"] != "scenario":
                    continue
                params = step["params"]
                target_id = params["scenario"]
                if not outgoing and target_id != scenario_id:
                    continue
                visibility = caller_location[1], params.get("scope")
                previous = {} if outgoing else _binding_targets(before, *visibility)
                targets = _binding_targets(catalog.get(target_id, {}), *visibility)
                for key, target in targets.items():
                    if previous.get(key) is target:
                        continue
                    try:
                        scenario_compose._bind_subscenario_inputs(
                            step, target, caller.get("inputs", {}), secrets_only=not outgoing,
                        )
                    except (scenario_format.FormatError, templating.TemplateError) as exc:
                        raise _failure(api, f"Scenario '{caller_id}': {exc}", "invalid_scenario") from exc


def iter_subscenario_triples(definition):
    """Yield validated `(step_id, scope, scenario_id)` triples from a normalized or raw definition dict."""
    if not isinstance(definition, dict):
        return
    steps = definition.get("steps")
    if not isinstance(steps, (list, tuple)):
        return
    for st in steps:
        if not isinstance(st, dict) or st.get("type") != "scenario":
            continue
        step_id = st.get("id")
        params = st.get("params")
        if not isinstance(step_id, str) or not isinstance(params, dict):
            continue
        req_scope = params.get("scope")
        target_id = params.get("scenario")
        if (req_scope is None or isinstance(req_scope, str)) and isinstance(target_id, str):
            yield (step_id, req_scope, target_id)


def find_retired_block_refs(conn, project_id, definition, *, prior_definition=None):
    """Return unshadowed retired built-in `type: 'scenario'` step references not grandfathered by `prior_definition`."""
    prior_refs = set(iter_subscenario_triples(prior_definition))
    found = []
    for step_id, req_scope, target_id in iter_subscenario_triples(definition):
        if (step_id, req_scope, target_id) in prior_refs:
            continue
        retired = scenario_registry.RETIRED_BUILTINS.get(target_id)
        if not retired or req_scope not in (None, "builtin"):
            continue
        if req_scope is None and conn is not None:
            keys = scenario_registry.scenario_storage_keys(target_id, project_id)
            marks = ",".join("?" for _ in keys)
            if conn.execute("SELECT 1 FROM metadata WHERE 1=1 AND key IN (" + marks + ") LIMIT 1", keys).fetchone() is not None:
                continue
        found.append({
            "step_id": step_id,
            "scenario": target_id,
            "scope": req_scope,
            "replacement": retired["replacement"],
            "hint": retired["hint"],
        })
    return found


def _reject_new_retired_block_refs(conn, api, project_id, definition, *, prior_definition=None):
    found = find_retired_block_refs(conn, project_id, definition, prior_definition=prior_definition)
    if found:
        first = found[0]
        raise _failure(
            api,
            f"Step '{first['step_id']}' references retired built-in '{first['scenario']}': {first['hint']}",
            "invalid_scenario",
        )


def change(conn, request, api, *, checked_project=None, author=None):
    """Apply an add, update or remove change object atomically inside the caller's transaction."""
    if not isinstance(request, dict):
        raise _failure(api, "Scenario change must be a JSON object", "invalid_scenario")
    action = request.get("action")
    if action not in CHANGE_FIELDS:
        raise _failure(api, "action must be add, update or remove", "invalid_scenario")
    unknown = sorted(set(request) - CHANGE_FIELDS[action])
    if unknown:
        raise _failure(api, "Unknown change fields: " + ", ".join(unknown), "invalid_scenario")

    scope = request.get("scope", "global")
    if scope not in ("global", "project"):
        raise _failure(api, "scope must be global or project", "invalid_scenario")
    project_id = request.get("project")
    if scope == "project":
        if not project_id:
            project_id = checked_project
        if not project_id:
            raise _failure(api, "project scope requires project or --project-path", "invalid_scenario")
        api.require_project(conn, project_id)
        if checked_project and project_id != checked_project:
            raise _failure(api, "Scenario project %s does not match --project-path project %s" % (
                project_id, checked_project), "project_mismatch")
    elif project_id is not None:
        raise _failure(api, "global scope cannot name a project", "invalid_scenario")

    author = author or rules.current_author()

    if action == "add":
        if "definition" not in request:
            raise _failure(api, "add requires definition", "invalid_scenario")
        try:
            definition = scenario_format.normalize(request["definition"])
        except scenario_format.UnsupportedVersion as exc:
            raise _failure(api, str(exc), "unsupported_scenario") from exc
        except scenario_format.FormatError as exc:
            raise _failure(api, str(exc), "invalid_scenario") from exc
        scenario_id = definition["id"]
        key = storage_key(scope, scenario_id, project_id)
        existing = conn.execute("SELECT 1 FROM metadata WHERE 1=1 AND key = ?", (key,)).fetchone()
        if existing is not None:
            raise _failure(api, "Scenario %s already exists in %s scope" % (scenario_id, scope), "conflict")
        _reject_new_retired_block_refs(conn, api, project_id, definition)
        _validate_block_change(conn, api, scope, project_id, scenario_id, definition)
        at = _change_time(conn, api)
        record = {
            "id": scenario_id,
            "scope": scope,
            "project_id": project_id,
            "version": 1,
            "sha256": scenario_format.digest(definition),
            "definition": definition,
            "source": _source(request.get("source"), api),
            "changed_by": author.by,
            "changed_by_agent": author.agent,
            "created_at": at,
            "updated_at": at,
        }
        conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                     (key, json.dumps(record, ensure_ascii=False, separators=(",", ":"))))
        _record_log(conn, at, "created", scope, project_id, scenario_id, None, record, author)
        return {"status": "created", "scenario": record}

    if action == "update":
        if "definition" not in request:
            raise _failure(api, "update requires definition", "invalid_scenario")
        expected = request.get("expected_updated_at")
        if not isinstance(expected, str) or not expected:
            raise _failure(api, "update requires expected_updated_at", "invalid_scenario")
        try:
            definition = scenario_format.normalize(request["definition"])
        except scenario_format.UnsupportedVersion as exc:
            raise _failure(api, str(exc), "unsupported_scenario") from exc
        except scenario_format.FormatError as exc:
            raise _failure(api, str(exc), "invalid_scenario") from exc
        scenario_id = request.get("id", definition["id"])
        if scenario_id != definition["id"]:
            raise _failure(api, "id does not match definition.id", "invalid_scenario")
        key = storage_key(scope, scenario_id, project_id)
        row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (key,)).fetchone()
        if row is None:
            raise api.NotFoundError("Unknown scenario: " + scenario_id)
        try:
            current = _decode(key, row[0])
        except scenario_format.UnsupportedVersion as exc:
            raise _failure(api, str(exc), "unsupported_scenario") from exc
        except ValueError as exc:
            raise _failure(api, str(exc), "invalid_scenario") from exc
        if current["updated_at"] != expected:
            raise _failure(api, "Conflict: scenario %s changed (stored %s, expected %s)" % (
                scenario_id, current["updated_at"], expected), "conflict")
        new_source = current["source"] if "source" not in request else _source(request.get("source"), api)
        if definition == current["definition"] and new_source == current["source"]:
            return {"status": "unchanged", "scenario": current}
        _reject_new_retired_block_refs(conn, api, project_id, definition, prior_definition=current["definition"])
        _validate_block_change(conn, api, scope, project_id, scenario_id, definition)
        at = _change_time(conn, api, previous=current["updated_at"])
        updated = {
            "id": scenario_id,
            "scope": scope,
            "project_id": project_id,
            "version": current["version"] + 1,
            "sha256": scenario_format.digest(definition),
            "definition": definition,
            "source": new_source,
            "changed_by": author.by,
            "changed_by_agent": author.agent,
            "created_at": current["created_at"],
            "updated_at": at,
        }
        conn.execute("UPDATE metadata SET value = ? WHERE 1=1 AND key = ?",
                     (json.dumps(updated, ensure_ascii=False, separators=(",", ":")), key))
        _record_log(conn, at, "updated", scope, project_id, scenario_id, current, updated, author)
        return {"status": "updated", "scenario": updated}

    # remove
    scenario_id = request.get("id")
    expected = request.get("expected_updated_at")
    if not isinstance(scenario_id, str) or not scenario_id:
        raise _failure(api, "remove requires id", "invalid_scenario")
    if not isinstance(expected, str) or not expected:
        raise _failure(api, "remove requires expected_updated_at", "invalid_scenario")
    key = storage_key(scope, scenario_id, project_id)
    row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key = ?", (key,)).fetchone()
    if row is None:
        raise api.NotFoundError("Unknown scenario: " + scenario_id)
    stored_version = _stored_version(row[0])
    if stored_version != expected:
        raise _failure(api, "Conflict: scenario %s changed (stored %s, expected %s)" % (
            scenario_id, stored_version, expected), "conflict")
    try:
        before = _decode(key, row[0])
    except ValueError:
        before = None
    _validate_block_change(conn, api, scope, project_id, scenario_id, None)
    at = _change_time(conn, api, previous=stored_version if _valid_version(stored_version) else None)
    conn.execute("DELETE FROM metadata WHERE 1=1 AND key = ?", (key,))
    _record_log(conn, at, "removed", scope, project_id, scenario_id, before, None, author)
    return {"status": "removed", "id": scenario_id, "scope": scope, "project_id": project_id}


def copy_template(conn, api, template_id, *, new_id=None, scope="global", project_id=None,
                  checked_project=None, author=None):
    """Copy a built-in template (or stored scenario) into workspace or project scope."""
    try:
        source = resolve(conn, template_id, checked_project or project_id)
    except scenario_format.UnsupportedVersion as exc:
        raise _failure(api, str(exc), "unsupported_scenario") from exc
    except ValueError as exc:
        raise _failure(api, str(exc), "invalid_scenario") from exc
    if source is None:
        raise api.NotFoundError(scenario_registry.unknown_scenario_message(template_id))
    definition = json.loads(json.dumps(source["definition"]))
    if new_id is not None:
        definition["id"] = new_id
    request = {
        "action": "add",
        "scope": scope,
        "definition": definition,
        "source": "copy:" + source["scope"] + ":" + source["id"],
    }
    if scope == "project":
        request["project"] = project_id or checked_project
    return change(conn, request, api, checked_project=checked_project, author=author)
