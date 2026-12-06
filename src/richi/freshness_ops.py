"""Git-drift scanning, policy writes, 1-click actions and Knowledge Auditor handoff."""

from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import time

from .errors import MemoryError
from .output import rendered as _render
from .revisions import next_timestamp
from . import freshness as _f
from .freshness import (
    ALL_KINDS,
    BUILT_IN_DEFAULTS,
    EDGE_SCAN_LIMIT,
    FORMAT,
    GIT_DIFF_LARGE_LINES,
    GIT_SCAN_SECONDS,
    GIT_SCAN_SOURCES,
    LOG_PREFIX,
    MAX_LOG,
    MAX_RULES,
    MIXED_MODES,
    OVERRIDE_PREFIX,
    POLICY_PROJECT_PREFIX,
    POLICY_WORKSPACE_KEY,
    RECORD_SCAN_LIMIT,
    RULE_PREFIX,
    cache_is_stale,
    cached_git_for,
    effective_workspace_settings,
    evaluate_record,
    load_cache,
    load_store,
    save_cache,
)

_clean_reason = _f._clean_reason
_decode_row = _f._decode_row
_decode_sources = _f._decode_sources
_dumps = _f._dumps
_error = _f._error
_now_iso = _f._now_iso
_short = _f._short
_table_exists = _f._table_exists
_today_utc = _f._today_utc
_update_cached_record = _f._update_cached_record
_validate_git_trigger = _f._validate_git_trigger
_validate_globs = _f._validate_globs
_validate_mode = _f._validate_mode
_validate_rule_id = _f._validate_rule_id
_validate_stored_override = _f._validate_stored_override
_validate_stored_policy = _f._validate_stored_policy
_validate_stored_rule = _f._validate_stored_rule
_validate_str_list = _f._validate_str_list
_validate_ttl = _f._validate_ttl


# ---------------------------------------------------------------------------
# Bounded local Git-drift scan (no checkout, no fetch, no working-tree writes)
# ---------------------------------------------------------------------------

def _diff_line_stat(diff_text):
    added = removed = 0
    for line in (diff_text or "").splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return {"added": added, "removed": removed, "lines": added + removed}


def _collect_scoped_records(conn, api, project=None):
    """Load bounded entries and entities (plus project_ids) for freshness inspection."""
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

    entities = []
    entity_scopes = {}
    if version >= 2:
        raw_edges = rows("SELECT * FROM graph_edges ORDER BY id LIMIT ?", (EDGE_SCAN_LIMIT,))
        for edge in raw_edges:
            if (edge["kind"] == "used_in" and edge["knowledge_state"] == "confirmed"
                    and edge["from_ref"].startswith("entity:") and edge["to_ref"].startswith("project:")):
                srcs = _decode_sources(edge, "edge")
                if srcs:
                    entity_scopes.setdefault(edge["from_ref"], set()).add(edge["to_ref"][8:])
        raw_entities = rows("SELECT * FROM entities ORDER BY id LIMIT ?", (RECORD_SCAN_LIMIT,))
        for ent in raw_entities:
            ent_ref = "entity:" + ent["id"]
            pids = sorted(entity_scopes.get(ent_ref, ()))
            if project is None or project in pids:
                ent["project_ids"] = pids
                ent["ref"] = ent_ref
                ent["family"] = "entity"
                entities.append(ent)

    records = []
    for entry in entries:
        entry["ref"] = "entry:" + entry["id"]
        entry["family"] = "entry"
        entry["project_ids"] = [
            r[0] for r in conn.execute("SELECT project_id FROM entry_projects WHERE entry_id = ? ORDER BY project_id", (entry["id"],))
        ]
        records.append(entry)
    records.extend(entities)
    return records


def scan_git_drift(conn, api, database, *, project=None, progress=None,
                   deadline_seconds=GIT_SCAN_SECONDS, source_limit=GIT_SCAN_SOURCES, save=True):
    """Compare Git-anchored records against local HEAD without checkout or writes."""
    from collections import deque
    from . import git_evidence

    git_sources, git_legacy = api.git_helpers()

    store = load_store(conn)
    records = _collect_scoped_records(conn, api, project=project)
    artifact_dir = git_sources._artifacts(database)
    deadline = time.monotonic() + deadline_seconds

    queues = []
    total_sources = 0
    for record in records:
        ref = record["ref"]
        # Skip exempt records unless explicitly overridden.
        base_eval = evaluate_record(record, ref, store)
        if base_eval["status"] == "exempt":
            continue
        sources = _decode_sources(record, record["family"])
        candidates = []
        for idx, source in enumerate(sources, 1):
            if "git" in source:
                repo_id = source["git"].get("repo_id") if isinstance(source["git"], dict) else None
                if project and repo_id and repo_id != project:
                    continue
                candidates.append((idx, source))
            elif source.get("reference", "").startswith("git:"):
                try:
                    _, path = git_legacy.parse(source)
                    if path is not None:
                        candidates.append((idx, source))
                except ValueError:
                    continue
        if candidates:
            queues.append((record, deque(candidates)))
            total_sources += len(candidates)

    if progress:
        progress("git_checks", done=0, total=min(total_sources, source_limit))

    repos = {}
    resolutions = {}
    observations = {}
    diff_cache = {}
    results_by_ref = {rec["ref"]: {"updated_at": rec["updated_at"], "results": []} for rec, _ in queues}
    checked = 0
    skipped = 0
    time_limit_reached = False
    errors = []

    def get_repo(repo_id):
        if repo_id not in repos:
            try:
                root = git_sources._repository(conn, repo_id, None, api)
                head = git_evidence._resolve(root, "HEAD")
                repos[repo_id] = {"root": root, "commit": head}
            except (ValueError, OSError, MemoryError) as exc:
                repos[repo_id] = {"error": _short(exc, 300)}
        return repos[repo_id]

    with git_evidence.operation_deadline(deadline):
        while any(q for _, q in queues):
            for record, q in queues:
                if not q:
                    continue
                idx, original = q.popleft()
                ref = record["ref"]
                if time.monotonic() >= deadline:
                    time_limit_reached = True
                    skipped += 1
                    results_by_ref[ref]["results"].append({
                        "source_index": idx, "status": "not_checked", "reason": "time_limit",
                    })
                    continue
                if checked >= source_limit:
                    skipped += 1
                    results_by_ref[ref]["results"].append({
                        "source_index": idx, "status": "not_checked", "reason": "source_limit",
                    })
                    continue
                item = {"source_index": idx, "status": "unavailable",
                        "source_kind": "structured" if "git" in original else "legacy_file"}
                try:
                    source = original
                    if "git" in source:
                        anchor = git_evidence.validate_anchor(source)["git"]
                        repo_id, path, captured = anchor["repo_id"], anchor["path"], anchor["commit"]
                    else:
                        commit, path = git_legacy.parse(source)
                        scope = tuple(git_legacy.project_ids(conn, record, ref, api))
                        key = (scope, commit, path)
                        if key not in resolutions:
                            try:
                                resolutions[key] = git_legacy.resolve(conn, record, ref, source, api, deadline=deadline)
                            except (ValueError, OSError, TimeoutError) as exc:
                                resolutions[key] = {"error": _short(exc, 300)}
                        resolved = resolutions[key]
                        if "error" in resolved:
                            raise ValueError(resolved["error"])
                        repo_id, captured = resolved["repo_id"], resolved["commit"]
                    if project and repo_id != project:
                        continue
                    item.update(repo_id=repo_id, path=path, captured_commit=captured)
                    repo = get_repo(repo_id)
                    if "error" in repo:
                        raise ValueError(repo["error"])
                    item["target_commit"] = repo["commit"]
                    if "git" not in original:
                        source = git_evidence.capture(repo["root"], repo_id, path, revision=captured)
                        if original.get("sha256") and original["sha256"] != source["sha256"]:
                            raise ValueError("legacy_hash_mismatch")
                    obs_key = (repo_id, json.dumps(source["git"], sort_keys=True), source["sha256"], repo["commit"])
                    if obs_key not in observations:
                        observations[obs_key] = git_evidence.check(
                            source, repo["root"], target=repo["commit"], worktree=False, artifact_dir=artifact_dir
                        )
                    obs = observations[obs_key]
                    item["status"] = obs["status"]
                    item["ancestry"] = obs.get("ancestry")
                    if obs.get("reason"):
                        item["reason"] = _short(obs["reason"], 300)
                    if obs["status"] == "changed":
                        if obs_key not in diff_cache:
                            try:
                                diff_obj = git_evidence.diff(
                                    source, repo["root"], target=repo["commit"], worktree=False, artifact_dir=artifact_dir
                                )
                                diff_cache[obs_key] = (
                                    {"binary": True, "added": 0, "removed": 0, "lines": 0}
                                    if diff_obj.get("binary")
                                    else _diff_line_stat(diff_obj.get("patch") or "")
                                )
                            except (ValueError, OSError, TimeoutError):
                                diff_cache[obs_key] = None
                        if diff_cache[obs_key] is not None:
                            item["diff_stat"] = diff_cache[obs_key]
                except (ValueError, OSError, MemoryError, TimeoutError) as exc:
                    item["reason"] = _short(exc, 300)
                    if len(errors) < 20:
                        errors.append(ref + "#" + str(idx) + ": " + item["reason"])
                results_by_ref[ref]["results"].append(item)
                checked += 1
                if progress:
                    progress("git_checks", done=checked, total=min(total_sources, source_limit))

    payload = {
        "checked_at": _now_iso(),
        "project": project,
        "checked_sources": checked,
        "skipped_sources": skipped,
        "total_sources": total_sources,
        "time_limit_reached": time_limit_reached,
        "complete": skipped == 0 and not time_limit_reached and not errors,
        "partial": skipped > 0 or time_limit_reached or bool(errors),
        "records": results_by_ref,
        "errors": errors,
    }
    if save:
        if progress:
            progress("saving", done=checked, total=min(total_sources, source_limit))
        if project is None:
            save_cache(database, payload)
        else:
            existing = load_cache(database) or {}
            merged_records = dict(existing.get("records") or {})
            merged_records.update(results_by_ref)
            project_checked = dict(existing.get("project_checked_at") or {})
            project_checked[project] = payload["checked_at"]
            merged = dict(existing)
            merged.update(
                checked_at=existing.get("checked_at") or payload["checked_at"],
                project_checked_at=project_checked,
                checked_sources=max(existing.get("checked_sources", 0), checked),
                skipped_sources=skipped if existing.get("checked_at") is None else existing.get("skipped_sources", 0),
                total_sources=max(existing.get("total_sources", 0), total_sources),
                complete=bool(existing.get("complete")) if existing.get("checked_at") else payload["complete"],
                partial=bool(existing.get("partial")) if existing.get("checked_at") else payload["partial"],
                records=merged_records,
                errors=errors[:20] if errors else (existing.get("errors") or [])[:20],
            )
            save_cache(database, merged)
    return payload


# ---------------------------------------------------------------------------
# Audit log and metadata writes
# ---------------------------------------------------------------------------

def _append_log(conn, entry):
    stamp = _now_iso()
    seq = hashlib.sha256((stamp + json.dumps(entry, ensure_ascii=False, sort_keys=True)).encode("utf-8")).hexdigest()[:8]
    key = LOG_PREFIX + stamp + ":" + seq
    record = dict(entry, recorded_at=stamp)
    conn.execute(
        "INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, _dumps(record)),
    )
    keys = [r[0] for r in conn.execute("SELECT key FROM metadata WHERE key GLOB ? ORDER BY key DESC", (LOG_PREFIX + "*",))]
    if len(keys) > MAX_LOG:
        conn.executemany("DELETE FROM metadata WHERE key = ?", [(k,) for k in keys[MAX_LOG:]])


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


# ---------------------------------------------------------------------------
# Policy management mutations
# ---------------------------------------------------------------------------

def policy_show(conn, api, *, project=None):
    if project is not None:
        project = api.identifier(project, "project")
        api.require_project(conn, project)
    store = load_store(conn)
    effective = effective_workspace_settings(store, project)
    rules = [
        dict(r, waiting_for_arch_index=bool(
            (r["match"].get("arch_node_ids") or r["match"].get("arch_zones")) and not r["match"].get("path_globs")
        ))
        for r in store["rules"]
        if project is None or r["scope"] == "workspace" or r["project_id"] == project
    ]
    overrides = sorted(store["overrides"].values(), key=lambda o: o["ref"])
    return {
        "project": project,
        "effective": effective,
        "workspace_policy": store["workspace_policy"],
        "project_policy": store["project_policies"].get(project) if project else None,
        "project_policies": store["project_policies"] if project is None else None,
        "rules": rules,
        "overrides": overrides,
        "invalid_policies": store["invalid_policies"],
        "unsupported_policies": store["unsupported_policies"],
    }


def policy_set(conn, api, *, scope="workspace", project=None, code_git_mode=None,
               external_days=None, hypothesis_days=None, living_days=None,
               mixed_mode=None, notify_threshold=None, notify_on_decision_git_drift=None,
               actor=None):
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

    if all(v is None for v in (code_git_mode, external_days, hypothesis_days, living_days,
                               mixed_mode, notify_threshold, notify_on_decision_git_drift)):
        raise _error("Provide at least one policy option to update")

    store = load_store(conn)
    existing = store["workspace_policy"] if scope == "workspace" else store["project_policies"].get(project)
    now = next_timestamp(_now_iso(), (existing["updated_at"],) if existing else ())
    record = dict(existing) if existing else {
        "format": FORMAT, "scope": scope, "project_id": project, "defaults": {}, "created_at": now,
    }
    defaults = dict(record.get("defaults") or {})
    if code_git_mode is not None:
        _validate_mode(code_git_mode, allow_inherit=False)
        cur = dict(defaults.get("code_git") or BUILT_IN_DEFAULTS["code_git"])
        cur["mode"] = code_git_mode
        if code_git_mode in ("git_only", "pinned"):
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
                       "before": existing, "after": record})
    return {"status": "updated" if existing else "created", "policy": record}


def rule_add(conn, api, rule_id, *, scope="workspace", project=None, mode=None, ttl_days=None,
             path_globs=None, kinds=None, source_types=None, arch_node_ids=None, arch_zones=None,
             git_trigger=None, priority=0, reason=None, actor=None):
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
    _validate_mode(mode, allow_inherit=False)
    _validate_ttl(ttl_days, allow_none=True)
    if mode in ("pinned", "git_only") and ttl_days is not None:
        raise _error("ttl_days cannot be set when mode is %s" % mode)
    _validate_git_trigger(git_trigger, allow_none=True)
    if type(priority) is not int or not -1000 <= priority <= 1000:
        raise _error("priority must be an integer between -1000 and 1000")

    match = {
        "path_globs": _validate_globs(path_globs),
        "kinds": _validate_str_list(kinds, "kinds", allowed=ALL_KINDS),
        "source_types": _validate_str_list(source_types, "source_types"),
        "arch_node_ids": _validate_str_list(arch_node_ids, "arch_node_ids"),
        "arch_zones": _validate_str_list(arch_zones, "arch_zones"),
    }
    if not any(match.values()):
        raise _error("Provide at least one selector (--path, --kind, --source-type, --arch-node or --arch-zone)")

    store = load_store(conn)
    existing = next((r for r in store["rules"] if r["id"] == rule_id), None)
    if existing is None and len(store["rules"]) >= MAX_RULES:
        raise _error("Workspace reached the limit of %d freshness rules" % MAX_RULES, "limit")

    now = next_timestamp(_now_iso(), (existing["updated_at"],) if existing else ())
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
                       "before": existing, "after": rule})
    return {"status": "updated" if existing else "created", "rule": rule}


def rule_remove(conn, rule_id, *, expected_updated_at, actor=None):
    key = RULE_PREFIX + rule_id
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise _error("Unknown freshness rule: " + rule_id, "not_found")
    data, _, err = _decode_row(key, row[0])
    actual = data.get("updated_at") if data else None
    if err is None and actual != expected_updated_at:
        raise _error("Freshness rule update conflict: expected_updated_at does not match", "conflict")
    _delete_metadata(conn, key)
    _append_log(conn, {"action": "rule_remove", "key": key, "changed_by": _actor_label(actor),
                       "before": data, "after": None})
    return {"status": "removed", "id": rule_id}


# ---------------------------------------------------------------------------
# 1-click record actions (confirm, set override, archive hypothesis, handoff)
# ---------------------------------------------------------------------------

def _load_target_record(conn, ref, api):
    git_sources, _ = api.git_helpers()

    family, record = git_sources._record(conn, ref, api)
    if family == "entity":
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= 2:
            record["project_ids"] = sorted({
                r[0][8:] for r in conn.execute(
                    "SELECT to_ref FROM graph_edges WHERE from_ref = ? AND kind = 'used_in' "
                    "AND knowledge_state = 'confirmed' AND substr(to_ref, 1, 8) = 'project:'",
                    (ref,),
                )
            })
        else:
            record["project_ids"] = []
    return family, record


def _save_target_record(conn, family, record, expected_updated_at, api, settings=None):
    payload = {k: v for k, v in record.items() if k not in ("created_at", "updated_at", "history")}
    if family == "entity":
        payload.pop("project_ids", None)
    payload["expected_updated_at"] = expected_updated_at
    if family == "entry":
        return api.entry_put(conn, payload, settings=settings)
    return api.graph.put(conn, payload, family, api, settings=settings)


def confirm_record(conn, ref, api, *, expected_updated_at, verified_at=None, reanchor_git=False,
                   source_index=None, repo_override=None, revision="HEAD", reason=None,
                   database=None, settings=None, actor=None, as_of=None):
    """Confirm a record's freshness (update verified_at and optionally re-anchor clean Git blobs)."""
    from . import git_evidence

    git_sources, _ = api.git_helpers()

    family, record = _load_target_record(conn, ref, api)
    if family == "entity" and record.get("kind") == "artifact":
        raise _error("Artifact entities are managed by artifact put and cannot be edited via freshness confirm", "managed_artifact")
    if expected_updated_at != record["updated_at"]:
        raise _error("Record update conflict for %s: expected_updated_at does not match; read it again" % ref, "conflict")

    target_date = _today_utc(as_of).isoformat() if verified_at is None else api.timestamp(verified_at, "verified_at")
    clean_reason = _clean_reason(reason, required=reanchor_git)
    sources = list(record["sources"])
    reanchored = []

    if reanchor_git:
        if source_index is not None:
            if type(source_index) is not int or not 1 <= source_index <= len(sources):
                raise _error("--source must be a 1-based index into the record's sources array")
            indices = [source_index]
        else:
            indices = [i for i, s in enumerate(sources, 1) if "git" in s]
        if not indices:
            raise _error("Record has no structured source.git anchor to re-anchor", "no_git_anchor")
        for idx in indices:
            src = sources[idx - 1]
            if "git" not in src:
                raise _error("Selected source #%d is not a structured Git anchor" % idx)
            anchor = git_evidence.validate_anchor(src)["git"]
            repo_id, path = anchor["repo_id"], anchor["path"]
            repo_root = git_sources._repository(conn, repo_id, repo_override, api)
            commit = git_evidence._resolve(repo_root, revision)
            if git_evidence._blob(repo_root, commit, path) is None:
                raise _error("File %s is deleted in %s; cannot re-anchor automatically" % (path, commit[:12]),
                             "file_deleted_in_head")
            fresh_src = git_evidence.capture(repo_root, repo_id, path, revision=commit, worktree=False)
            merged = dict(fresh_src)
            for keep in ("label", "locator", "measurements"):
                if keep in src:
                    merged[keep] = src[keep]
            sources[idx - 1] = merged
            reanchored.append({"source_index": idx, "path": path, "from_commit": anchor["commit"], "to_commit": commit})

    updated = dict(record, verified_at=target_date, sources=sources)
    write_result = _save_target_record(conn, family, updated, expected_updated_at, api, settings=settings)
    _, after = _load_target_record(conn, ref, api)

    # Clear active snooze_until while preserving pinned/mode overrides.
    ov_key = OVERRIDE_PREFIX + ref
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (ov_key,)).fetchone()
    if row is not None:
        ov_data, req_level, err = _decode_row(ov_key, row[0])
        if req_level is None and err is None and ov_data.get("snooze_until") is not None:
            if ov_data.get("mode", "inherit") == "inherit" and ov_data.get("ttl_days") is None:
                _delete_metadata(conn, ov_key)
            else:
                ov_data["snooze_until"] = None
                ov_data["snooze_set_at"] = None
                ov_data["updated_at"] = next_timestamp(_now_iso(), (ov_data.get("updated_at"),))
                _put_metadata(conn, ov_key, ov_data)

    who = _actor_label(actor)
    _append_log(conn, {
        "action": "confirm_reanchor" if reanchor_git else "confirm",
        "ref": ref,
        "changed_by": who,
        "reason": clean_reason,
        "verified_at": after["verified_at"],
        "reanchored": reanchored,
        "updated_at": after["updated_at"],
    })
    if database is not None:
        _update_cached_record(database, ref, after["updated_at"], drop=True)

    return {
        "ref": ref,
        "status": write_result["status"],
        "verified_at": after["verified_at"],
        "updated_at": after["updated_at"],
        "reanchored": reanchored,
        "reason": clean_reason,
        "changed_by": who,
    }


def set_override(conn, ref, api, *, pin=False, mode=None, ttl_days=None, git_trigger=None,
                 snooze_days=None, snooze_until=None, clear=False, reason=None,
                 also_confirm=False, expected_updated_at=None, as_of=None,
                 database=None, settings=None, actor=None):
    """Create, update, or clear a per-record freshness override (pin, mode, snooze)."""
    family, record = _load_target_record(conn, ref, api)
    today = _today_utc(as_of)
    ov_key = OVERRIDE_PREFIX + ref
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (ov_key,)).fetchone()
    existing = None
    if row is not None:
        existing, req_level, err = _decode_row(ov_key, row[0])
        if req_level is not None:
            raise _error("Override requires a newer Richi (format %d)" % req_level, "unsupported")
        if err is not None:
            existing = None

    who = _actor_label(actor)
    if clear:
        if any(v for v in (pin, mode, ttl_days, git_trigger, snooze_days, snooze_until, also_confirm)):
            raise _error("--clear cannot be combined with other override options")
        _delete_metadata(conn, ov_key)
        _append_log(conn, {"action": "override_clear", "ref": ref, "changed_by": who, "before": existing, "after": None})
        return {"ref": ref, "status": "cleared" if existing else "unchanged", "override": None}

    if pin and mode is not None and mode != "pinned":
        raise _error("Choose --pin or --mode, not conflicting values")
    if snooze_days is not None and snooze_until is not None:
        raise _error("Choose --snooze-days or --snooze-until, not both")

    new_mode = "pinned" if pin else (mode if mode is not None else (existing.get("mode", "inherit") if existing else "inherit"))
    _validate_mode(new_mode, allow_inherit=True)
    if ttl_days is not None:
        _validate_ttl(ttl_days, allow_none=False)
        if new_mode in ("pinned", "git_only"):
            raise _error("ttl_days cannot be set with mode %s" % new_mode)
        if new_mode == "inherit":
            new_mode = "calendar"
    new_ttl = None if new_mode in ("pinned", "git_only") else (
        ttl_days if ttl_days is not None else (existing.get("ttl_days") if existing else None)
    )
    new_trigger = _validate_git_trigger(git_trigger, allow_none=True) if git_trigger is not None else (
        existing.get("git_trigger") if existing else None
    )

    new_snooze = existing.get("snooze_until") if existing else None
    new_snooze_set = existing.get("snooze_set_at") if existing else None
    if snooze_days is not None:
        if type(snooze_days) is not int or not 1 <= snooze_days <= 3650:
            raise _error("snooze_days must be an integer between 1 and 3650")
        new_snooze = (today + timedelta(days=snooze_days)).isoformat()
        new_snooze_set = today.isoformat()
    elif snooze_until is not None:
        parsed_until = _today_utc(snooze_until)
        if parsed_until <= today:
            raise _error("snooze_until must be strictly later than %s" % today.isoformat())
        new_snooze = parsed_until.isoformat()
        new_snooze_set = today.isoformat()

    if not any((pin, mode is not None, ttl_days is not None, git_trigger is not None,
                snooze_days is not None, snooze_until is not None)):
        raise _error("Specify --pin, --mode, --snooze-days, --snooze-until or --clear")

    clean_reason = _clean_reason(reason, required=False)
    now = next_timestamp(_now_iso(), (existing.get("updated_at"),) if existing else ())
    override_obj = {
        "format": FORMAT,
        "ref": ref,
        "mode": new_mode,
        "ttl_days": new_ttl,
        "git_trigger": new_trigger,
        "snooze_until": new_snooze,
        "snooze_set_at": new_snooze_set,
        "reason": clean_reason if clean_reason is not None else (existing.get("reason") if existing else None),
        "created_at": existing["created_at"] if existing else now,
        "updated_at": now,
        "changed_by": who,
    }
    _validate_stored_override(ov_key, override_obj)
    if also_confirm:
        if expected_updated_at is None:
            raise _error("--also-confirm requires --expected-updated-at")
        if family == "entity" and record.get("kind") == "artifact":
            raise _error("Artifact entities cannot be confirmed via freshness set --also-confirm", "managed_artifact")
        if expected_updated_at != record["updated_at"]:
            raise _error("Record update conflict for %s: expected_updated_at does not match" % ref, "conflict")
    _put_metadata(conn, ov_key, override_obj)
    _append_log(conn, {"action": "override_set", "ref": ref, "changed_by": who,
                       "before": existing, "after": override_obj})

    confirmed = None
    if also_confirm:
        if not record.get("verified_at"):
            updated = dict(record, verified_at=today.isoformat())
            _save_target_record(conn, family, updated, expected_updated_at, api, settings=settings)
            _, after = _load_target_record(conn, ref, api)
            confirmed = {"verified_at": after["verified_at"], "updated_at": after["updated_at"]}
            if database is not None:
                _update_cached_record(database, ref, after["updated_at"], drop=True)
        else:
            confirmed = {"verified_at": record["verified_at"], "updated_at": record["updated_at"]}

    result = {"ref": ref, "status": "updated" if existing else "created", "override": override_obj}
    if confirmed is not None:
        result["confirmed"] = confirmed
    return result


def archive_hypothesis(conn, ref, api, *, expected_updated_at, reason=None, database=None, settings=None, actor=None):
    """Transition a non-tracker draft hypothesis to knowledge_state='superseded'."""
    family, record = _load_target_record(conn, ref, api)
    if family not in ("entry", "entity"):
        raise _error("Only entry or entity hypotheses can be archived", "invalid_target")
    if family == "entity" and record.get("kind") == "artifact":
        raise _error("Artifact entities are managed by artifact put", "managed_artifact")
    if record.get("knowledge_state") != "hypothesis":
        raise _error("Only records in knowledge_state 'hypothesis' can be archived via freshness archive", "not_a_hypothesis")
    if family == "entry" and _table_exists(conn, "tracker_items"):
        row = conn.execute(
            "SELECT project_id, role, state FROM tracker_items WHERE entry_id = ? LIMIT 1",
            (record["id"],),
        ).fetchone()
        if row is not None:
            pid, role, state = row
            if role == "todo":
                raise _error(
                    "Tracker to-do %s is managed by the tracker (state=%s); use `richi tracker defer %s --project %s --request-id KEY` instead"
                    % (record["id"], state, record["id"], pid),
                    "tracker_todo",
                )
            raise _error("Active tracker task %s cannot be archived via freshness archive" % record["id"], "tracker_task")
    if expected_updated_at != record["updated_at"]:
        raise _error("Record update conflict for %s: expected_updated_at does not match" % ref, "conflict")

    clean_reason = _clean_reason(reason, required=False)
    updated = dict(record, knowledge_state="superseded")
    write_result = _save_target_record(conn, family, updated, expected_updated_at, api, settings=settings)
    _, after = _load_target_record(conn, ref, api)
    _delete_metadata(conn, OVERRIDE_PREFIX + ref)
    who = _actor_label(actor)
    _append_log(conn, {
        "action": "archive_hypothesis",
        "ref": ref,
        "changed_by": who,
        "reason": clean_reason,
        "updated_at": after["updated_at"],
    })
    if database is not None:
        _update_cached_record(database, ref, after["updated_at"], drop=True)
    return {
        "ref": ref,
        "status": write_result["status"],
        "knowledge_state": after["knowledge_state"],
        "updated_at": after["updated_at"],
        "reason": clean_reason,
        "changed_by": who,
    }


# ---------------------------------------------------------------------------
# Status, Show, and Knowledge Auditor handoff packet
# ---------------------------------------------------------------------------

def _allowed_actions(record, evaluation, family):
    if family == "entity" and record.get("kind") == "artifact":
        return ["pin" if not evaluation["pinned"] else "unpin", "snooze", "handoff"]
    actions = []
    status = evaluation["status"]
    if status == "git_drift":
        deleted = (evaluation.get("git_summary") or {}).get("deleted", 0)
        actions.append("show_diff")
        if not deleted:
            actions.append("confirm_reanchor")
        actions.append("handoff")
    elif status in ("stale", "unverified", "future_date", "invalid_date", "git_unverified"):
        actions.append("confirm")
        actions.append("unpin" if evaluation["pinned"] else "pin")
        actions.append("snooze")
        actions.append("handoff")
    elif status == "quarantine_expired":
        actions.append("snooze")
        if family in ("entry", "entity"):
            actions.append("archive_hypothesis")
        actions.append("handoff")
    else:
        actions.append("unpin" if evaluation["pinned"] else "pin")
    return actions


def _item_bucket(status):
    if status in ("git_drift", "git_unverified"):
        return "git_drift"
    if status == "stale":
        return "ttl_expired"
    if status == "quarantine_expired":
        return "hypothesis_quarantine"
    if status in ("unverified", "future_date", "invalid_date"):
        return "unverified"
    return None


def inspect_status(conn, api, database, *, project=None, check_git=False, group=None,
                   limit=20, offset=0, max_chars=16000, as_of=None, progress=None):
    """Build bounded freshness summary and paginated actionable queue."""
    today = _today_utc(as_of)
    if project is not None:
        project = api.identifier(project, "project")
        api.require_project(conn, project)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise _error("limit must be between 1 and 200")
    if type(offset) is not int or offset < 0:
        raise _error("offset must be a nonnegative integer")
    if type(max_chars) is not int or not 2000 <= max_chars <= 100000:
        raise _error("max_chars must be between 2000 and 100000")

    if check_git:
        cache = scan_git_drift(conn, api, database, project=project, progress=progress, save=(project is None))
    else:
        cache = load_cache(database)

    store = load_store(conn)
    records = _collect_scoped_records(conn, api, project=project)

    summary = {
        "total": len(records),
        "actionable": 0,
        "git_drift": 0,
        "ttl_expired": 0,
        "hypothesis_quarantine": 0,
        "unverified": 0,
        "pinned": 0,
        "snoozed": 0,
        "fresh": 0,
        "exempt": 0,
        "unanchored_code": 0,
        "decision_git_drift": 0,
    }
    actionable_items = []

    for record in records:
        ref = record["ref"]
        git_results = cached_git_for(ref, record, cache)
        ev = evaluate_record(record, ref, store, as_of=today, git_results=git_results)
        if ev["unanchored_code"]:
            summary["unanchored_code"] += 1
        bucket = _item_bucket(ev["status"])
        if bucket is not None:
            summary["actionable"] += 1
            summary[bucket] += 1
            if ev["status"] == "git_drift" and record.get("kind") in ("decision", "procedure"):
                summary["decision_git_drift"] += 1
            if group is None or group == bucket:
                drifted = [
                    r for r in (git_results or []) if r.get("status") in ("changed", "deleted", "unavailable")
                ]
                large_diff = (
                    (ev.get("git_summary") or {}).get("max_diff_lines", 0) > GIT_DIFF_LARGE_LINES
                    or len((ev.get("git_summary") or {}).get("drifted_paths", ())) > 1
                )
                actionable_items.append({
                    "ref": ref,
                    "id": record["id"],
                    "family": record["family"],
                    "kind": record["kind"],
                    "title": _short(record.get("title", record["id"]), 220),
                    "knowledge_state": record["knowledge_state"],
                    "work_state": record.get("work_state"),
                    "project_ids": record.get("project_ids", [])[:8],
                    "verified_at": record.get("verified_at"),
                    "updated_at": record["updated_at"],
                    "expected_updated_at": record["updated_at"],
                    "bucket": bucket,
                    "freshness": ev,
                    "git_details": drifted[:5],
                    "large_diff": large_diff,
                    "allowed_actions": _allowed_actions(record, ev, record["family"]),
                })
        elif ev["status"] in ("pinned", "snoozed", "fresh", "exempt"):
            summary[ev["status"]] += 1

    bucket_rank = {"git_drift": 0, "ttl_expired": 1, "hypothesis_quarantine": 2, "unverified": 3}
    actionable_items.sort(key=lambda item: (
        bucket_rank.get(item["bucket"], 9),
        -(item["freshness"].get("age_days") or 0),
        item["ref"],
    ))

    total_matching = len(actionable_items)
    page = actionable_items[offset:offset + limit]
    eff = effective_workspace_settings(store, project)
    git_scan_meta = None
    if cache:
        effective_checked = (
            (cache.get("project_checked_at") or {}).get(project)
            if project else cache.get("checked_at")
        ) or cache.get("checked_at")
        stale_flag = cache_is_stale({"checked_at": effective_checked})
        git_scan_meta = {
            "checked_at": effective_checked,
            "workspace_checked_at": cache.get("checked_at"),
            "checked_sources": cache.get("checked_sources", 0),
            "skipped_sources": cache.get("skipped_sources", 0),
            "total_sources": cache.get("total_sources", 0),
            "complete": bool(cache.get("complete")),
            "partial": bool(cache.get("partial")),
            "stale_cache": stale_flag,
            "errors": (cache.get("errors") or [])[:5],
        }

    response = {
        "as_of": today.isoformat(),
        "project": project,
        "group": group,
        "summary": summary,
        "notify_threshold": eff["notify_threshold"],
        "notify_on_decision_git_drift": eff["notify_on_decision_git_drift"],
        "last_git_scan": git_scan_meta,
        "total_items": total_matching,
        "offset": offset,
        "items": page,
        "invalid_policies": store["invalid_policies"],
        "unsupported_policies": store["unsupported_policies"],
    }
    return _fit_status(response, total_matching, offset, max_chars)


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
    measure()
    return response


def show_record(conn, ref, api, database, *, check_git=False, as_of=None):
    """Inspect complete freshness evaluation and inheritance trace for one record."""
    from . import git_evidence

    git_sources, git_legacy = api.git_helpers()

    today = _today_utc(as_of)
    family, record = _load_target_record(conn, ref, api)
    store = load_store(conn)
    git_results = None

    if check_git:
        artifact_dir = git_sources._artifacts(database)
        sources = _decode_sources(record, family)
        git_results = []
        for idx, source in enumerate(sources, 1):
            if "git" not in source and not source.get("reference", "").startswith("git:"):
                continue
            item = {"source_index": idx, "status": "unavailable",
                    "source_kind": "structured" if "git" in source else "legacy_file"}
            try:
                checked_source = source
                if "git" in source:
                    anchor = git_evidence.validate_anchor(source)["git"]
                    repo_id, path, captured = anchor["repo_id"], anchor["path"], anchor["commit"]
                else:
                    commit, path = git_legacy.parse(source)
                    if path is None:
                        continue
                    resolved = git_legacy.resolve(conn, record, ref, source, api)
                    repo_id, captured = resolved["repo_id"], resolved["commit"]
                repo_root = git_sources._repository(conn, repo_id, None, api)
                head = git_evidence._resolve(repo_root, "HEAD")
                item.update(repo_id=repo_id, path=path, captured_commit=captured, target_commit=head)
                if "git" not in source:
                    checked_source = git_evidence.capture(repo_root, repo_id, path, revision=captured)
                obs = git_evidence.check(checked_source, repo_root, target=head, worktree=False, artifact_dir=artifact_dir)
                item["status"] = obs["status"]
                item["ancestry"] = obs.get("ancestry")
                if obs.get("reason"):
                    item["reason"] = _short(obs["reason"], 300)
                if obs["status"] == "changed":
                    diff_obj = git_evidence.diff(checked_source, repo_root, target=head, worktree=False, artifact_dir=artifact_dir)
                    item["diff_stat"] = (
                        {"binary": True, "added": 0, "removed": 0, "lines": 0}
                        if diff_obj.get("binary")
                        else _diff_line_stat(diff_obj.get("patch") or "")
                    )
            except (ValueError, OSError, MemoryError, TimeoutError) as exc:
                item["reason"] = _short(exc, 300)
            git_results.append(item)
    else:
        cache = load_cache(database)
        git_results = cached_git_for(ref, record, cache)

    ev = evaluate_record(record, ref, store, as_of=today, git_results=git_results)
    return {
        "ref": ref,
        "id": record["id"],
        "family": family,
        "kind": record.get("kind"),
        "title": record.get("title"),
        "knowledge_state": record.get("knowledge_state"),
        "work_state": record.get("work_state"),
        "verified_at": record.get("verified_at"),
        "updated_at": record.get("updated_at"),
        "expected_updated_at": record.get("updated_at"),
        "project_ids": record.get("project_ids", []),
        "as_of": today.isoformat(),
        "freshness": ev,
        "override": store["overrides"].get(ref),
        "git_checks": git_results or [],
        "allowed_actions": _allowed_actions(record, ev, family),
    }


def build_handoff(conn, api, database, *, project=None, refs=None, as_of=None, workspace=None):
    """Generate a deterministic review packet and prompt for the Knowledge Auditor service chat."""
    today = _today_utc(as_of)
    cache = load_cache(database)
    store = load_store(conn)
    selected_items = []

    if refs:
        for ref in refs:
            family, record = _load_target_record(conn, ref, api)
            git_results = cached_git_for(ref, record, cache)
            ev = evaluate_record(record, ref, store, as_of=today, git_results=git_results)
            selected_items.append((record, ev, git_results or []))
    else:
        report = inspect_status(conn, api, database, project=project, check_git=False,
                                limit=25, offset=0, max_chars=80000, as_of=today)
        for item in report["items"]:
            selected_items.append((item, item["freshness"], item.get("git_details") or []))

    bundle_items = []
    lines = [
        "Разбери пакет устаревших или изменившихся карточек знаний в пространстве Richi %s (на %s)."
        % (workspace or "(локальная база)", today.isoformat()),
        "Правила проверки: прочитай полные карточки, проверь актуальный код/тесты или первоисточники, "
        "не обновляй verified_at без фактической проверки. Если вывод подтверждён — используй "
        "`richi freshness confirm REF --expected-updated-at TS [--reanchor-git --reason \"...\"]`. "
        "Если решение устарело — подготовь замену/supersedes с сохранением истории.",
        "",
    ]

    for record, ev, git_details in selected_items[:25]:
        ref = ev["ref"]
        title = _short(record.get("title", ref), 160)
        expected = record.get("updated_at")
        drifted = [d for d in git_details if d.get("status") in ("changed", "deleted")]
        commands = ["richi fetch --ref " + ref]
        for detail in drifted[:3]:
            commands.append("richi sources diff --ref %s --source %d" % (ref, detail["source_index"]))
        bundle_items.append({
            "ref": ref,
            "title": title,
            "status": ev["status"],
            "class": ev["class"],
            "reason": ev["recheck_reason"],
            "expected_updated_at": expected,
            "drifted_sources": drifted,
            "commands": commands,
        })
        detail_bits = [ev["status"], ev["class"]]
        if ev.get("age_days") is not None and ev.get("ttl_days") is not None:
            detail_bits.append("%dd/%dd" % (ev["age_days"], ev["ttl_days"]))
        if drifted:
            paths = ", ".join(
                "%s (%s%s)" % (
                    d.get("path", "?"),
                    d["status"],
                    ", +%d/-%d" % (d["diff_stat"]["added"], d["diff_stat"]["removed"]) if d.get("diff_stat") else "",
                )
                for d in drifted[:3]
            )
            detail_bits.append(paths)
        lines.append("- %s | %s | %s | expected_updated_at=%s" % (ref, title, " · ".join(detail_bits), expected))
        for cmd in commands[1:]:
            lines.append("    " + cmd)

    if not bundle_items:
        lines.append("Карточек, требующих разбора, не найдено.")

    return {
        "as_of": today.isoformat(),
        "workspace": workspace,
        "project": project,
        "count": len(bundle_items),
        "items": bundle_items,
        "prompt": "\n".join(lines),
    }


def summary_for_punisher(conn, api, database=None, *, as_of=None):
    """Compute lightweight freshness summary + signature component for notifications."""
    today = _today_utc(as_of)
    store = load_store(conn)
    eff = effective_workspace_settings(store)
    cache = load_cache(database) if database is not None else None
    records = _collect_scoped_records(conn, api, project=None)
    stale_count = 0
    quarantine_count = 0
    git_drift_count = 0
    decision_git_drift = 0
    identity_rows = []

    for record in records:
        ref = record["ref"]
        git_results = cached_git_for(ref, record, cache)
        ev = evaluate_record(record, ref, store, as_of=today, git_results=git_results)
        st = ev["status"]
        if st == "git_drift":
            git_drift_count += 1
            if record.get("kind") in ("decision", "procedure"):
                decision_git_drift += 1
            identity_rows.append([ref, st, (ev.get("git_summary") or {}).get("drifted_paths", [])])
        elif st == "stale":
            stale_count += 1
            identity_rows.append([ref, st])
        elif st == "quarantine_expired":
            quarantine_count += 1
            identity_rows.append([ref, st])

    identity_rows.sort()
    threshold = eff["notify_threshold"]
    notify_drift = eff["notify_on_decision_git_drift"]
    total_stale = stale_count + quarantine_count + git_drift_count
    should_notify = bool(
        (threshold > 0 and total_stale >= threshold)
        or (notify_drift and decision_git_drift >= 1)
    )
    return {
        "stale": stale_count,
        "quarantine_expired": quarantine_count,
        "git_drift": git_drift_count,
        "decision_git_drift": decision_git_drift,
        "total_aging_or_drift": total_stale,
        "notify_threshold": threshold,
        "notify_on_decision_git_drift": notify_drift,
        "should_notify": should_notify,
        "identity_rows": identity_rows,
    }


_FRESHNESS_HTTP_ERRORS = {
    "not_found": 404,
    "conflict": 409,
    "exists": 409,
    "busy": 503,
    "store_changed": 409,
    "reason_required": 400,
    "file_deleted_in_head": 409,
    "not_a_hypothesis": 409,
    "tracker_todo": 409,
    "tracker_task": 409,
    "managed_artifact": 409,
    "no_git_anchor": 400,
    "unsupported": 409,
    "limit": 400,
}


def _refresh_map_notification(on_refresh, conn, api, database):
    if on_refresh is None:
        return
    from . import punisher

    try:
        report = punisher.workspace_map_report(conn, api, database=database)
        on_refresh(report)
    except (MemoryError, OSError, ValueError):
        pass


def _parse_status_query(query_str):
    from urllib.parse import parse_qs

    parsed = parse_qs(query_str or "", keep_blank_values=False)
    allowed = {"project", "group", "page", "limit"}
    if set(parsed) - allowed:
        raise _error("Unknown freshness status query parameter")
    project = parsed["project"][0] if "project" in parsed else None
    group = parsed["group"][0] if "group" in parsed else None
    if group is not None and group not in ("git_drift", "ttl_expired", "hypothesis_quarantine", "unverified"):
        raise _error("Invalid freshness group")
    limit = 5
    if "limit" in parsed:
        try:
            limit = int(parsed["limit"][0])
        except ValueError as exc:
            raise _error("Invalid limit") from exc
        if not 1 <= limit <= 50:
            raise _error("limit must be between 1 and 50")
    page = 1
    if "page" in parsed:
        try:
            page = int(parsed["page"][0])
        except ValueError as exc:
            raise _error("Invalid page") from exc
        if page < 1 or page > 10000:
            raise _error("page must be between 1 and 10000")
    return project, group, page, limit


def _map_status_view(conn, api, database, *, project=None, group=None, page=1, limit=5, editing=False):
    status_data = inspect_status(
        conn, api, database, project=project, check_git=False, group=group,
        limit=limit, offset=(page - 1) * limit, max_chars=80000,
    )
    pol_data = policy_show(conn, api, project=project)
    projects = [
        {"id": r[0], "name": r[1]}
        for r in conn.execute("SELECT id, name FROM projects ORDER BY id")
    ]
    return dict(status_data, policy=pol_data, projects=projects, page=page, limit=limit, editing=editing)


def _extract_view(body, *, default_project=None):
    if not isinstance(body, dict):
        return default_project, None, 1, 5
    vp = body.get("view_project", default_project)
    vg = body.get("view_group")
    if vp is not None and not isinstance(vp, str):
        vp = default_project
    if vg not in (None, "git_drift", "ttl_expired", "hypothesis_quarantine", "unverified"):
        vg = None
    try:
        page = max(1, min(10000, int(body.get("view_page", 1))))
    except (TypeError, ValueError):
        page = 1
    try:
        limit = max(1, min(50, int(body.get("view_limit", 5))))
    except (TypeError, ValueError):
        limit = 5
    return vp, vg, page, limit


def map_freshness_request(action, *, api, settings, database, workspace=None, store_key=None, expected_store=None,
                          body=None, query="", editing=False, progress=None, lock=None, db_matches=None, on_refresh=None):
    """Execute one /api/freshness/* request for the local map server.

    Returns (http_status, response_dict). All mutating actions require the
    caller to have verified the edit key before calling.
    """
    from contextlib import closing
    from . import artifact_workspace

    if (settings is None or settings.database.resolve() != Path(database).resolve()
            or (workspace is not None and settings.workspace != workspace)):
        return 409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"}
    if store_key is not None and expected_store != store_key and (expected_store is not None or action != "status"):
        return 409, {"error": "The map now serves a different store", "code": "store_changed"}
    if action == "progress":
        if db_matches is not None and not db_matches():
            return 409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"}
        return 200, progress.snapshot() if progress is not None else {"state": "idle"}

    changing = action in ("check", "action", "policy")
    if changing and lock is not None and not lock.acquire(blocking=False):
        return 503, {"error": "A freshness operation is already in progress", "code": "busy"}

    partial = None
    if action == "check" and progress is not None:
        progress.start("freshness")

    try:
        with artifact_workspace.operation_lock(settings):
            artifact_workspace.check_pending(settings)
            if db_matches is not None and not db_matches():
                return 409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"}

            if action == "status":
                project, group, page, limit = _parse_status_query(query)
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    return 200, _map_status_view(
                        conn, api, database, project=project, group=group, page=page, limit=limit, editing=editing,
                    )

            if action == "handoff":
                if not isinstance(body, dict) or set(body) - {"project", "refs"}:
                    return 400, {"error": "Invalid handoff request", "code": "invalid_request"}
                refs = body.get("refs")
                if refs is not None and (not isinstance(refs, list) or not all(isinstance(r, str) for r in refs)):
                    return 400, {"error": "refs must be a list of strings", "code": "invalid_request"}
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    packet = build_handoff(
                        conn, api, database, project=body.get("project"),
                        refs=refs or None, workspace=settings.workspace,
                    )
                return 200, packet

            if action == "check":
                if not isinstance(body, dict) or set(body) - {"project", "view_group", "view_page", "view_limit"}:
                    return 400, {"error": "Invalid check request", "code": "invalid_request"}
                project = body.get("project")
                if project is not None and not isinstance(project, str):
                    return 400, {"error": "project must be a string or null", "code": "invalid_request"}
                vp, vg, page, limit = _extract_view(body, default_project=project)
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    scan = scan_git_drift(
                        conn, api, database, project=project,
                        progress=progress.update if progress else None, save=True,
                    )
                    partial = bool(scan.get("partial"))
                    _refresh_map_notification(on_refresh, conn, api, database)
                    return 200, _map_status_view(
                        conn, api, database, project=vp, group=vg, page=page, limit=limit, editing=True,
                    )

            if action == "action":
                if not isinstance(body, dict) or not isinstance(body.get("action"), str) or not isinstance(body.get("ref"), str):
                    return 400, {"error": "Supply action and ref", "code": "invalid_request"}
                op = body["action"]
                ref = body["ref"]
                vp, vg, page, limit = _extract_view(body)
                with closing(api.connect_workspace(database, readonly=False)) as conn, api.transaction(conn, write=True):
                    api.backend(conn)
                    if op == "confirm":
                        act_res = confirm_record(
                            conn, ref, api, expected_updated_at=body.get("expected_updated_at"),
                            verified_at=body.get("verified_at"), reanchor_git=False,
                            reason=body.get("reason"), database=database, settings=settings, actor="richi map",
                        )
                    elif op == "confirm_reanchor":
                        act_res = confirm_record(
                            conn, ref, api, expected_updated_at=body.get("expected_updated_at"),
                            reanchor_git=True, source_index=body.get("source"),
                            reason=body.get("reason"), database=database, settings=settings, actor="richi map",
                        )
                    elif op == "pin":
                        fam, rec = _load_target_record(conn, ref, api)
                        is_artifact = fam == "entity" and rec.get("kind") == "artifact"
                        want_confirm = (
                            bool(body.get("also_confirm", not is_artifact))
                            and body.get("expected_updated_at") is not None
                        )
                        act_res = set_override(
                            conn, ref, api, pin=True, reason=body.get("reason"),
                            also_confirm=want_confirm,
                            expected_updated_at=body.get("expected_updated_at"),
                            database=database, settings=settings, actor="richi map",
                        )
                    elif op in ("unpin", "clear_snooze", "clear"):
                        act_res = set_override(conn, ref, api, clear=True, database=database, settings=settings, actor="richi map")
                    elif op == "snooze":
                        days = body.get("snooze_days", 30)
                        act_res = set_override(
                            conn, ref, api, snooze_days=days, reason=body.get("reason"),
                            database=database, settings=settings, actor="richi map",
                        )
                    elif op == "archive_hypothesis":
                        act_res = archive_hypothesis(
                            conn, ref, api, expected_updated_at=body.get("expected_updated_at"),
                            reason=body.get("reason"), database=database, settings=settings, actor="richi map",
                        )
                    else:
                        return 400, {"error": "Unknown freshness action: " + op, "code": "invalid_request"}
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    _refresh_map_notification(on_refresh, conn, api, database)
                    view = _map_status_view(
                        conn, api, database, project=vp, group=vg, page=page, limit=limit, editing=True,
                    )
                return 200, dict(view, action_result=act_res)

            if action == "policy":
                if not isinstance(body, dict) or not isinstance(body.get("op"), str):
                    return 400, {"error": "Supply policy op", "code": "invalid_request"}
                op = body["op"]
                vp, vg, page, limit = _extract_view(body, default_project=body.get("project"))
                with closing(api.connect_workspace(database, readonly=False)) as conn, api.transaction(conn, write=True):
                    api.backend(conn)
                    if op == "set":
                        op_res = policy_set(
                            conn, api, scope=body.get("scope", "workspace"), project=body.get("project"),
                            code_git_mode=body.get("code_git_mode"), external_days=body.get("external_days"),
                            hypothesis_days=body.get("hypothesis_days"), living_days=body.get("living_days"),
                            mixed_mode=body.get("mixed_mode"), notify_threshold=body.get("notify_threshold"),
                            notify_on_decision_git_drift=body.get("notify_on_decision_git_drift"),
                            actor="richi map",
                        )
                    elif op == "rule-add":
                        op_res = rule_add(
                            conn, api, body.get("id"), scope=body.get("scope", "workspace"),
                            project=body.get("project"), mode=body.get("mode"), ttl_days=body.get("ttl_days"),
                            path_globs=body.get("path_globs"), kinds=body.get("kinds"),
                            source_types=body.get("source_types"), git_trigger=body.get("git_trigger"),
                            priority=body.get("priority", 0), reason=body.get("reason"), actor="richi map",
                        )
                    elif op == "rule-remove":
                        op_res = rule_remove(
                            conn, body.get("id"), expected_updated_at=body.get("expected_updated_at"),
                            actor="richi map",
                        )
                    else:
                        return 400, {"error": "Unknown policy operation: " + op, "code": "invalid_request"}
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    _refresh_map_notification(on_refresh, conn, api, database)
                    view = _map_status_view(
                        conn, api, database, project=vp, group=vg, page=page, limit=limit, editing=True,
                    )
                return 200, dict(view, result=op_res)

            return 400, {"error": "Unknown freshness endpoint", "code": "invalid_request"}
    except MemoryError as exc:
        code = exc.code or "invalid_request"
        return _FRESHNESS_HTTP_ERRORS.get(code, 400), {"error": str(exc), "code": code}
    except OSError as exc:
        return 503, {"error": str(exc), "code": "unavailable"}
    finally:
        if action == "check" and progress is not None:
            progress.finish(partial)
        if changing and lock is not None:
            lock.release()

