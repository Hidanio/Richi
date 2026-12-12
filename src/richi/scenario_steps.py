"""Scenario run primitives, context rendering, built-in Richi steps, baselines and waiting gates."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import shlex
import time
from types import SimpleNamespace
import unicodedata

from . import agents, artifact_format, artifact_objects, artifact_shortlinks, git_evidence, rules, scenario_compose, scenario_findings, scenario_format, scenario_registry, scenarios, templating
from .errors import ArtifactError
from .scenario_findings import FP_TAG, _parse_fp_summary, _sanitize_untrusted


LEASE_SECONDS = 30 * 60
MAX_REPORT_BYTES = 1024 * 1024
MAX_REASON = 4000
MAX_EVIDENCE_ITEMS = 100
MAX_GIT_EVIDENCE = 20
ACTIVE_RUN_STATUSES = ("running", "waiting", "paused")
TERMINAL_RUN_STATUSES = ("done", "failed", "cancelled")
_GIT_REV = re.compile(r"[0-9A-Za-z][0-9A-Za-z._/@~^-]{0,199}\Z")
MAX_ARTIFACTS = 50
_RUN_META_COLUMN_KEYS = frozenset(("kind", "parent_run_id", "fork_from", "user_task_id"))
_UNSET = object()
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")


def require_scenario_schema(conn, api):
    if not scenario_registry.has_scenario_tables(conn):
        error = api.MemoryError("Scenario runs require migrating this workspace to add scenario tables; run richi migrate, which backs up the store first")
        error.code = "migration_required"
        raise error


require_v4 = require_scenario_schema


def decode_run_meta(run_row):
    """Build run metadata view from authoritative scenario_runs columns + extensible meta_json."""
    if not run_row:
        return {}
    if isinstance(run_row, tuple):
        if len(run_row) != 5:
            return {}
        run_row = {
            "run_kind": run_row[0],
            "parent_run_id": run_row[1],
            "fork_from": run_row[2],
            "user_task_id": run_row[3],
            "meta_json": run_row[4],
        }
    keys = set(run_row.keys())
    raw_meta = run_row["meta_json"] if "meta_json" in keys else "{}"
    out = {}
    if raw_meta:
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                out.update(parsed)
        except (ValueError, TypeError):
            pass
    rk = run_row["run_kind"] if "run_kind" in keys else None
    out["kind"] = rk if rk in ("prod", "eval", "fork") else "prod"
    for col in ("parent_run_id", "fork_from", "user_task_id"):
        if col in keys and run_row[col] is not None:
            out[col] = run_row[col]
    return out


def split_run_meta(meta):
    """Split a run metadata dict into (run_kind, parent_run_id, fork_from, user_task_id, meta_json_str)."""
    if not isinstance(meta, dict):
        return "prod", None, None, None, "{}"
    rk = meta.get("kind") or "prod"
    if rk not in ("prod", "eval", "fork"):
        rk = "prod"
    parent_run_id = meta.get("parent_run_id")
    fork_from = meta.get("fork_from")
    user_task_id = meta.get("user_task_id")
    extra = {k: v for k, v in meta.items() if k not in _RUN_META_COLUMN_KEYS and v is not None}
    return (
        rk,
        str(parent_run_id) if parent_run_id is not None else None,
        str(fork_from) if fork_from is not None else None,
        str(user_task_id) if user_task_id is not None else None,
        json.dumps(extra, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )


def set_run_meta(conn, run_id, meta):
    """Update run_kind, lineage columns and meta_json directly on scenario_runs (zero metadata orphans)."""
    if meta is None or not isinstance(meta, dict):
        return
    cur = conn.execute(
        "SELECT run_kind, parent_run_id, fork_from, user_task_id, meta_json FROM scenario_runs WHERE id = ?",
        (str(run_id),),
    ).fetchone()
    if cur is None:
        return
    if not meta:
        rk, parent_run_id, fork_from, user_task_id, meta_json_str = "prod", None, None, None, "{}"
    else:
        merged = decode_run_meta(cur)
        for key, val in meta.items():
            if val is None:
                merged.pop(key, None)
            else:
                merged[key] = val
        rk, parent_run_id, fork_from, user_task_id, meta_json_str = split_run_meta(merged)
        if parent_run_id is not None:
            exists = conn.execute("SELECT 1 FROM scenario_runs WHERE id = ?", (parent_run_id,)).fetchone()
            if exists is None:
                raise ValueError(f"Unknown parent_run_id: {parent_run_id}")
    conn.execute(
        "UPDATE scenario_runs SET run_kind = ?, parent_run_id = ?, fork_from = ?, "
        "user_task_id = ?, meta_json = ? WHERE id = ?",
        (rk, parent_run_id, fork_from, user_task_id, meta_json_str, str(run_id)),
    )


def get_run_meta(conn, run_id):
    row = conn.execute(
        "SELECT run_kind, parent_run_id, fork_from, user_task_id, meta_json FROM scenario_runs WHERE id = ?",
        (str(run_id),),
    ).fetchone()
    if row is None:
        return {}
    return decode_run_meta(row)


def failed_retry_counts(conn, run_id, meta, steps, *, events=None):
    """Count retries granted after a failed report, per expanded step instance."""
    if "failed_retries" in meta:
        return meta["failed_retries"]

    # Older snapshots counted lease grants. Recover retries from an intact journal;
    # after pruning, retain the previous conservative budget on ambiguous steps.
    if events is None:
        events = conn.execute(
            "SELECT action, step_key FROM scenario_events WHERE run_id = ? "
            "AND action IN ('run_started', 'step_failed', 'retried') ORDER BY id", (run_id,),
        )
    events = iter(events)
    if next(events, (None, None))[0] != "run_started":
        return {s["step_key"]: s["attempts"] - 1 for s in steps if s["attempts"] > 1}
    counts = {}
    failed = set()
    for action, key in events:
        if action == "step_failed":
            failed.add(key)
        elif action == "retried" and key in failed:
            counts[key] = counts.get(key, 0) + 1
            failed.remove(key)
    return counts


def _decode_baseline_fingerprints(raw):
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items() if isinstance(k, str) and isinstance(v, str) and k and v}


def _encode_baseline_fingerprints(mapping):
    if not isinstance(mapping, dict) or not mapping:
        return "{}"
    clean = {str(k): str(v) for k, v in mapping.items() if isinstance(k, str) and isinstance(v, str) and k and v}
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_artifact_uri_syntax(uri, store_uuid=None):
    """Parse canonical `richi://artifact/<store_uuid>/<id>/versions/<version_uid>[/<path>]` via artifact_objects.parse."""
    if not isinstance(uri, str) or not uri or len(uri) > 1500 or "\x00" in uri:
        raise ArtifactError("invalid_path", "Expected a non-empty richi://artifact/... URI")
    eff_store = store_uuid
    if eff_store is None:
        prefix = "richi://artifact/"
        parts = uri[len(prefix):].split("/") if uri.startswith(prefix) else [""]
        if not artifact_format.valid_uuid(parts[0]):
            raise ArtifactError("invalid_path", "Expected richi://artifact/<store_uuid>/<id>/versions/<version_uid>[/<path>]")
        eff_store = parts[0]
    return artifact_objects.parse(uri, eff_store)


def normalize_report_artifacts(conn, report, run_row):
    """Resolve and validate artifact references in a copy shared by preflight and report acceptance."""
    items = report.get("artifacts")
    if items is None:
        return [], []
    items = list(items) if isinstance(items, list) else items
    return items, _validate_artifact_items(conn, items, run_row=run_row)


def _project_artifact_prefix(proj_id):
    """Map an arbitrary `projects.id` (`<= 200` printable chars) to a collision-safe `[A-Za-z0-9_-]{1,50}` slug."""
    if not proj_id:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,50}", proj_id):
        return proj_id
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "-", proj_id).strip("-")[:40].rstrip("-") or "proj"
    digest6 = hashlib.sha256(proj_id.encode("utf-8")).hexdigest()[:6]
    return f"{ascii_part}-{digest6}"


def build_storage_step_context(conn, run_row, rendered_payload, prefix):
    """Build live Richi Artifact Store (/#storage) context for a claimed or previewed `storage` step."""
    run_keys = set(run_row.keys()) if run_row else set()
    run_id = str(run_row["id"]) if ("id" in run_keys and run_row["id"]) else ""
    run_kind = (run_row["run_kind"] if ("run_kind" in run_keys and run_row["run_kind"]) else None) or "prod"
    run_proj = run_row["project_id"] if "project_id" in run_keys else None
    raw_task = run_row["task_entry_id"] if "task_entry_id" in run_keys else None
    task_id = raw_task if (run_kind == "prod" and run_proj is not None and raw_task is not None) else None
    tables = scenario_registry.existing_tables(conn)
    run_meta = (
        decode_run_meta(run_row)
        if "meta_json" in run_keys
        else (get_run_meta(conn, run_id) if (conn is not None and run_id and "scenario_runs" in tables) else {})
    )
    has_art = scenario_registry.ARTIFACT_TABLES.issubset(tables)
    store_uuid = None
    if conn is not None and "metadata" in tables:
        srow = conn.execute("SELECT value FROM metadata WHERE key = 'artifact_store_uuid'").fetchone()
        store_uuid = srow[0] if srow and srow[0] else None
    store_ready = bool(has_art and store_uuid and artifact_format.valid_uuid(store_uuid))
    registered_projects = (
        [r[0] for r in conn.execute("SELECT id FROM projects ORDER BY id").fetchall()]
        if conn is not None and "projects" in tables
        else []
    )

    raw_aid = re.sub(r"[^A-Za-z0-9_-]+", "-", (rendered_payload.get("artifact_id") or "").strip()).strip("-")[:120]
    art_type = re.sub(r"[^A-Za-z0-9_-]+", "-", (rendered_payload.get("artifact_type") or "").strip()).strip("-")[:64] or "report"
    eff_proj = run_proj or (registered_projects[0] if len(registered_projects) == 1 else None)
    proj_slug = _project_artifact_prefix(eff_proj)
    existing = None
    foreign_collision = False
    disambiguated = False
    effective_id = raw_aid

    allow_catalog_read = bool(store_ready and "entities" in tables)
    as_of_cutoff_iso = None
    if run_kind == "eval":
        mem_mode = run_meta.get("memory_mode") or "clean"
        if mem_mode in ("clean", "with_fp_only"):
            allow_catalog_read = False
        elif mem_mode == "as_of_commit":
            as_of_dt = scenario_findings._parse_utc(run_meta.get("commit_time"))
            if as_of_dt is None:
                allow_catalog_read = False
            else:
                max_dt = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
                as_of_cutoff_iso = _format_iso(min(max_dt, as_of_dt + timedelta(seconds=1)))

    def _lookup_head(cand_id):
        if as_of_cutoff_iso is not None:
            head_row = conn.execute(
                "SELECT v.version_uid, e.title, c.artifact_type, v.version "
                "FROM artifact_versions v "
                "JOIN entities e ON e.id = v.entity_id "
                "JOIN artifact_catalog c USING(entity_id) "
                "WHERE v.entity_id = ? AND v.closed = 1 AND v.created_at <= ? "
                "ORDER BY v.version DESC LIMIT 1",
                ("artifact:" + cand_id, as_of_cutoff_iso),
            ).fetchone()
        else:
            head_row = conn.execute(
                "SELECT v.version_uid, e.title, c.artifact_type, v.version "
                "FROM artifact_versions v "
                "JOIN entities e ON e.id = v.entity_id "
                "JOIN artifact_catalog c USING(entity_id) "
                "WHERE v.entity_id = ? AND v.closed = 1 "
                "ORDER BY v.version DESC LIMIT 1",
                ("artifact:" + cand_id,),
            ).fetchone()
        if head_row is None:
            return None, []
        linked_projs = [
            r[0]
            for r in conn.execute(
                "SELECT project_id FROM artifact_projects WHERE entity_id = ? ORDER BY project_id",
                ("artifact:" + cand_id,),
            ).fetchall()
        ]
        return head_row, linked_projs

    if raw_aid:
        prefixed_base = (
            f"{proj_slug}-{raw_aid}"[:120].rstrip("-")
            if (proj_slug and not raw_aid.startswith(proj_slug + "-"))
            else raw_aid
        )
        if run_kind == "fork":
            fork_hash = hashlib.sha256((run_id or "fork").encode("utf-8")).hexdigest()[:8]
            fork_stem = (prefixed_base or "artifact")[:106].rstrip("-") or "artifact"
            effective_id = f"{fork_stem}-fork-{fork_hash}"
            candidates = [effective_id]
        elif prefixed_base and prefixed_base != raw_aid:
            candidates = [prefixed_base, raw_aid]
            effective_id = prefixed_base
        else:
            candidates = [raw_aid]
            effective_id = raw_aid

        if allow_catalog_read:
            for cand in candidates:
                head, linked = _lookup_head(cand)
                if head is not None:
                    if run_proj is not None and run_proj not in linked:
                        if cand == effective_id:
                            foreign_collision = True
                        continue
                    foreign_collision = False
                    effective_id = cand
                    existing = {
                        "id": cand,
                        "head_version_uid": head[0],
                        "head_uri": f"richi://artifact/{store_uuid}/{cand}/versions/{head[0]}",
                        "title": head[1],
                        "type": head[2],
                        "version": head[3],
                        "projects": linked,
                    }
                    break
            if foreign_collision and run_proj is not None and run_kind != "eval":
                disambig_hash = hashlib.sha256(f"project:{run_proj}:{raw_aid}".encode("utf-8")).hexdigest()[:6]
                disambig_id = f"{effective_id[:113].rstrip('-')}-{disambig_hash}"
                head_d, linked_d = _lookup_head(disambig_id)
                if head_d is None:
                    effective_id = disambig_id
                    foreign_collision = False
                    disambiguated = True
                elif run_proj in linked_d:
                    effective_id = disambig_id
                    foreign_collision = False
                    disambiguated = True
                    existing = {
                        "id": disambig_id,
                        "head_version_uid": head_d[0],
                        "head_uri": f"richi://artifact/{store_uuid}/{disambig_id}/versions/{head_d[0]}",
                        "title": head_d[1],
                        "type": head_d[2],
                        "version": head_d[3],
                        "projects": linked_d,
                    }
                else:
                    effective_id = ""
            elif foreign_collision:
                effective_id = ""

    if run_kind == "eval":
        eval_store_uid = store_uuid if (store_uuid and artifact_format.valid_uuid(store_uuid)) else "00000000-0000-4000-8000-000000000000"
        dry_slug = effective_id or "eval-artifact"
        dry_uri = f"richi://artifact/{eval_store_uid}/{dry_slug}/versions/00000000-0000-4000-8000-000000000001"
        out = {
            "initialized": store_ready,
            "mode": "eval_dry_run",
            "project_id": run_proj,
            "registered_projects": registered_projects,
            "artifact_task_id": None,
            "recommended_base": existing["head_version_uid"] if existing else "0",
            "existing": existing,
            "dry_run_artifact_uri": dry_uri,
            "commands": {
                "put_stdin": None,
                "eval_note": (
                    "Eval runs are read-only against /#storage: do NOT execute `richi artifact put`; "
                    "pass `dry_run_artifact_uri` in `report.artifacts` when an artifact URI is required."
                ),
                "workspace_only_note": "Eval runs must not mutate workspace /#storage state.",
            },
        }
        if effective_id:
            out["effective_artifact_id"] = effective_id
        return out

    recommended_base = None if foreign_collision else (existing["head_version_uid"] if existing else "0")
    id_arg = shlex.quote(effective_id) if (effective_id and not foreign_collision) else "NEW_PROJECT_ARTIFACT_ID"
    resolved_proj = eff_proj or (existing["projects"][0] if (existing and existing.get("projects")) else None)
    proj_arg = shlex.quote(resolved_proj) if resolved_proj else "PROJECT_ID"
    task_flag = f" --task {shlex.quote(task_id)}" if task_id else ""
    if existing:
        put_cmd = (
            f"{prefix}artifact put - --name FILE.md --id {id_arg}"
            f" --base {shlex.quote(recommended_base)} --project {proj_arg}{task_flag} --request-id REQ_ID"
        )
    else:
        put_cmd = (
            f"{prefix}artifact put - --name FILE.md --id {id_arg}"
            f" --title TITLE --type {shlex.quote(art_type)} --base 0 --project {proj_arg}{task_flag} --request-id REQ_ID"
        )

    out = {
        "initialized": store_ready,
        "mode": "fork_isolated" if run_kind == "fork" else "live",
        "project_id": run_proj,
        "registered_projects": registered_projects,
        "artifact_task_id": task_id,
        "recommended_base": recommended_base,
        "existing": existing,
        "commands": {
            "put_stdin": put_cmd,
            "shorten": f"{prefix}artifact shorten URI",
            "list": f"{prefix}artifact list" + (f" --project {shlex.quote(run_proj)}" if run_proj else ""),
            "diff": f"{prefix}artifact diff PREV_URI NEW_URI",
            "workspace_only_note": "Omit --project-path and --project on whole-workspace `richi artifact verify`, `repack`, and `backup --output DIR`.",
        },
    }
    if disambiguated:
        out["disambiguated_from_foreign"] = True
    if foreign_collision:
        out["project_mismatch"] = True
    if effective_id and not foreign_collision:
        out["effective_artifact_id"] = effective_id
    return out


def _validate_artifact_items(conn, artifacts, *, run_row=None):
    """Read-only verification of `report.artifacts` against `artifact_objects.parse` and SQLite catalog tables."""
    if not isinstance(artifacts, list) or len(artifacts) > MAX_ARTIFACTS:
        return ["report.artifacts must be a list of at most %d richi://artifact/... URIs" % MAX_ARTIFACTS]
    if not artifacts:
        return []
    run_kind = ((run_row["run_kind"] if run_row and "run_kind" in run_row.keys() else None) or "prod")
    run_proj = run_row["project_id"] if run_row and "project_id" in run_row.keys() else None
    store_uuid = None
    has_art_tables = False
    if conn is not None:
        has_art_tables = scenario_registry.has_artifact_tables(conn)
        srow = conn.execute("SELECT value FROM metadata WHERE key = 'artifact_store_uuid'").fetchone()
        store_uuid = srow[0] if srow and srow[0] else None

    if conn is None or not store_uuid or not artifact_format.valid_uuid(store_uuid) or (run_kind != "eval" and not has_art_tables):
        return ["report.artifacts failed: artifact store is not initialized in this workspace"]

    reasons = []
    for idx, item in enumerate(artifacts):
        if isinstance(item, str):
            uri = item
        elif isinstance(item, dict):
            if not set(item).issubset({"uri", "kind", "title"}):
                reasons.append(f"report.artifacts[{idx}] may only contain keys uri, kind, title")
                continue
            bad_opt = False
            for opt in ("kind", "title"):
                if opt in item:
                    val = item[opt]
                    if not isinstance(val, str) or len(val) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
                        reasons.append(f"report.artifacts[{idx}].{opt} must be single-line text <= 200 chars")
                        bad_opt = True
            if bad_opt:
                continue
            uri = item.get("uri")
        else:
            reasons.append(f"report.artifacts[{idx}] must be a URI string or object")
            continue

        if isinstance(uri, str) and artifact_shortlinks.is_short(uri):
            try:
                uri = artifact_shortlinks.expand(conn, uri, project=run_proj if run_kind != "eval" else None)
            except ArtifactError as exc:
                reasons.append(f"report.artifacts[{idx}] invalid artifact short link ({exc.code}): {exc}")
                continue
            artifacts[idx] = uri if isinstance(item, str) else dict(item, uri=uri)

        try:
            entity_id, version_uid, rel_path = _parse_artifact_uri_syntax(uri, store_uuid=store_uuid)
        except ArtifactError as exc:
            reasons.append(f"report.artifacts[{idx}] invalid richi://artifact/ URI ({exc.code}): {exc}")
            continue

        if run_kind == "eval":
            continue

        vrow = conn.execute(
            "SELECT closed, project_id FROM artifact_versions WHERE entity_id = ? AND version_uid = ?",
            (entity_id, version_uid),
        ).fetchone()
        if vrow is None:
            reasons.append(f"report.artifacts[{idx}] unknown artifact version: {entity_id}@{version_uid}")
            continue
        if not vrow[0]:
            reasons.append(f"report.artifacts[{idx}] artifact version is not sealed (closed=1 required): {entity_id}@{version_uid}")
            continue
        if run_proj is not None and vrow[1] != run_proj:
            linked = conn.execute(
                "SELECT 1 FROM artifact_projects WHERE entity_id = ? AND project_id = ?",
                (entity_id, run_proj),
            ).fetchone()
            if linked is None:
                reasons.append(f"report.artifacts[{idx}] artifact {entity_id} is not visible in project '{run_proj}'")
                continue
        if rel_path is not None:
            frow = conn.execute(
                "SELECT 1 FROM artifact_files WHERE entity_id = ? AND version_uid = ? AND path = ?",
                (entity_id, version_uid, rel_path),
            ).fetchone()
            if frow is None:
                reasons.append(f"report.artifacts[{idx}] file '{rel_path}' not found in {entity_id}@{version_uid}")
    return reasons


def _failure(api, message, code, **details):
    error = api.MemoryError(message)
    error.code = code
    if details:
        error.details = details
    return error


def _parse_iso(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


def _format_iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _now_dt(api, now_override=None):
    if now_override is not None:
        return now_override if isinstance(now_override, datetime) else _parse_iso(now_override)
    return _parse_iso(api.now())


def _no_nul(value, name, api, limit=None):
    if value is None:
        return None
    if not isinstance(value, str):
        raise _failure(api, name + " must be text", "invalid_input")
    if "\x00" in value:
        raise _failure(api, name + " must not contain NUL bytes", "invalid_input")
    if limit is not None and len(value) > limit:
        raise _failure(api, "%s is longer than %d characters" % (name, limit), "invalid_input")
    return value


def _render_field(template_str, context, *, line=False, limit=None, field="field", empty=True, strict_format=False):
    """Render a template and enforce one-line / non-empty / length profiles on the rendered text (C3)."""
    parsed = templating.parse_template(template_str)
    rendered = templating.render(parsed, context)
    if not empty and not rendered.strip():
        raise ValueError("%s rendered to empty text" % field)
    if limit is not None and len(rendered) > limit:
        raise ValueError("%s rendered longer than %d characters" % (field, limit))
    if line:
        if scenario_format._BAD_LINE_CHARS.search(rendered):
            raise ValueError("%s rendered with forbidden line breaks or control characters" % field)
        if strict_format and any(unicodedata.category(ch) == "Cf" for ch in rendered):
            raise ValueError("%s rendered with invisible format characters" % field)
    return rendered


def _substituted_values(template_str, context, secrets):
    """List of {path, value} substituted into a command template (secrets masked)."""
    parsed = templating.parse_template(template_str)
    shown = []
    for expr in parsed.expressions():
        path = expr.path
        is_secret = len(path.parts) >= 2 and path.parts[0] == "inputs" and path.parts[1] in secrets
        if is_secret:
            shown.append({"path": path.text, "value": "<secret>"})
            continue
        try:
            raw = templating.lookup(context, path)
            shown.append({"path": path.text, "value": raw})
        except templating.Unresolved:
            shown.append({"path": path.text, "value": None})
    return shown


def _record_event(conn, at, scenario_id, run_id, step_key, action, chat, agent, detail=None):
    conn.execute(
        "INSERT INTO scenario_events(at, scenario_id, run_id, step_key, action, chat, agent, detail_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (at, scenario_id, run_id, step_key, action, chat, agent,
         json.dumps(detail or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
    )
    scenarios.auto_prune_events(conn, at)


def _load_run(conn, run_id, api):
    row = conn.execute("SELECT * FROM scenario_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise api.NotFoundError("Unknown scenario run: " + run_id)
    return dict(row)


def _check_run_project(run_row, checked_project, api):
    """Verify --project-path matches the run's project scope (R2-J04)."""
    if checked_project is None:
        return
    if run_row["project_id"] is None:
        raise _failure(api, "Run %s is workspace-wide and not bound to project %s; omit --project-path" % (
            run_row["id"], checked_project), "project_mismatch")
    if run_row["project_id"] != checked_project:
        raise _failure(api, "Run %s belongs to project %s, not --project-path project %s" % (
            run_row["id"], run_row["project_id"], checked_project), "project_mismatch")


def _check_expected_revision(run_row, expected_revision, api):
    """Optimistic concurrency check on run revision (R2-J22)."""
    if expected_revision is not None:
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise _failure(api, "expected_revision must be an integer >= 1", "invalid_input")
        if run_row["revision"] != expected_revision:
            raise _failure(api, "Conflict: run %s changed (stored revision %d, expected %d)" % (
                run_row["id"], run_row["revision"], expected_revision), "conflict")


def _load_steps(conn, run_id):
    rows = conn.execute(
        "SELECT * FROM scenario_steps WHERE run_id = ? ORDER BY position, COALESCE(matrix_index, -1), step_key",
        (run_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _step_by_id_map(definition):
    return {step["id"]: step for step in definition["steps"]}


def _validate_runtime_secrets(secrets_runtime, definition, api):
    """Validate --secret keys/values against declared secret inputs (R2-J19, B-04)."""
    if not secrets_runtime:
        return {}
    specs = definition.get("inputs") or {}
    secret_names = {name for name, spec in specs.items() if spec["type"] == "secret"}
    validated = {}
    for key, val in secrets_runtime.items():
        if key not in secret_names:
            raise _failure(api, "Unknown secret input: " + str(key), "invalid_input")
        try:
            checked = scenario_format.check_input(key, specs[key], val)
        except scenario_format.FormatError as exc:
            raise _failure(api, str(exc), "invalid_input") from exc
        if checked == "":
            if specs[key].get("required"):
                raise _failure(api, "Missing required secret input: " + key, "missing_input", missing_inputs=[key])
            continue
        validated[key] = checked
    return validated


def _build_steps_context(step_rows, definition):
    """Build the `steps` dict for templating/conditions, with aggregate shape for matrix steps (A2, R2-J16)."""
    by_def = _step_by_id_map(definition)
    grouped = {}
    for row in step_rows:
        grouped.setdefault(row["step_id"], []).append(row)

    result = {}
    for step_id, rows in grouped.items():
        spec = by_def.get(step_id, {})
        if "matrix" not in spec:
            row = rows[0]
            if row["status"] in ("done", "failed") and row["result_json"]:
                payload = json.loads(row["result_json"])
                payload["status"] = row["status"]
                if "artifacts" in scenario_format.STEP_KINDS.get(spec.get("type"), {}).get("results", ()) and "artifacts" not in payload:
                    payload["artifacts"] = []
                result[step_id] = payload
            elif row["status"] == "skipped":
                reason_txt = str(row["reason"]).strip() if row["reason"] else ""
                result[step_id] = {
                    "status": "skipped",
                    "summary": ("skipped: " + reason_txt) if reason_txt else "skipped",
                }
            else:
                result[step_id] = {"status": row["status"]}
            continue

        # Matrix step: placeholder row before expansion or N instance rows after expansion.
        if len(rows) == 1 and rows[0]["matrix_index"] is None:
            result[step_id] = {"status": rows[0]["status"], "items": [], "data": {}, "files": [], "artifacts": []}
            continue

        items, files, artifacts = [], [], []
        data_buckets = {}
        statuses = []
        for row in rows:
            statuses.append(row["status"])
            parsed = json.loads(row["result_json"]) if row["result_json"] else {}
            matrix_vals = json.loads(row["matrix_json"]) if row["matrix_json"] else {}
            item = dict(parsed)
            item["key"] = row["step_key"]
            item["matrix"] = matrix_vals
            item["status"] = row["status"]
            items.append(item)
            if row["status"] == "done":
                for file_path in parsed.get("files") or []:
                    files.append(file_path)
                for art in parsed.get("artifacts") or []:
                    artifacts.append(art)
                for key, val in (parsed.get("data") or {}).items():
                    data_buckets.setdefault(key, []).append(val)

        aggregated_data = {}
        for key, vals in data_buckets.items():
            if all(isinstance(v, list) for v in vals):
                merged = []
                for v in vals:
                    merged.extend(v)
                aggregated_data[key] = merged
            else:
                aggregated_data[key] = vals

        if all(st == "skipped" for st in statuses):
            agg_status = "skipped"
        elif any(st == "failed" for st in statuses):
            agg_status = "failed"
        elif all(st in ("done", "skipped") for st in statuses):
            agg_status = "done"
        else:
            agg_status = "running"

        result[step_id] = {
            "status": agg_status, "items": items, "data": aggregated_data,
            "files": files, "artifacts": artifacts,
        }
    return result


def legacy_eval_worktree_steps(run_row, definition):
    """Steps in early built-in review templates that did not declare a Git target."""
    if run_row["run_kind"] != "eval":
        return set()
    steps = definition["steps"]
    # Agent steps that render params.text with the review target; deep-review publishes from a storage step.
    instructions = {step["id"] for step in steps if step["type"] in ("instruction", "storage")}
    affected = set()
    if run_row["scope"] == "builtin" and "target" not in definition.get("inputs", {}):
        if run_row["scenario_id"] == "pre-commit-review":
            affected.add("diff_check")
        elif run_row["scenario_id"] == "deep-review":
            affected.update(instructions)
    for block in steps:
        source = block.get("_block_source", {})
        if source.get("scope") != "builtin" or source.get("id") not in ("deep-review", "pre-commit-review"):
            continue
        if "eval_pin" not in block.get("_block_inputs", {}).get("target", {}):
            affected.update(instructions.intersection(block["_block_steps"]))
    return affected


def instruction_text(step_spec, run_row, definition):
    instruction = step_spec["params"]["text"]
    if step_spec["id"] not in legacy_eval_worktree_steps(run_row, definition):
        return instruction
    if step_spec.get("_block_parent"):
        raise ValueError(f"Frozen block '{step_spec['_block_parent']}' has no verified historical target. "
                         "Fork from the block with --use-latest or start a new eval.")
    meta = decode_run_meta(run_row)
    if not meta.get("base_rev") or not meta.get("head_rev"):
        raise ValueError("This historical run has no pinned Git revisions")
    target = f"{meta['base_rev']}...{meta['head_rev']}"
    if run_row["scenario_id"] == "pre-commit-review":
        return instruction.replace("the local git diff (staged and unstaged)", target, 1)
    if step_spec["id"] == "self_review":
        return instruction.replace("the current branch or working-tree changes", target, 1)
    return f"Review target: {target}. {instruction}"


def _context(run_row, step_rows, definition, *, project_path=None, agent=None, now_dt=None, secrets_runtime=None,
             block_entries=None):
    stored_inputs = json.loads(run_row["inputs_json"])
    input_specs = definition.get("inputs") or {}
    secret_names = {name for name, spec in input_specs.items() if spec["type"] == "secret"}
    inputs = {}
    for key, val in stored_inputs.items():
        if key in secret_names:
            if secrets_runtime and key in secrets_runtime:
                inputs[key] = secrets_runtime[key]
            elif secrets_runtime is None and val == "<secret>":
                # Present redacted secret is truthy; omitted/empty secret is absent so both `inputs.tok` and `inputs.tok != null` are False.
                inputs[key] = "<present>"
        else:
            inputs[key] = val
    if secrets_runtime:
        for key, val in secrets_runtime.items():
            if key in secret_names:
                inputs[key] = val
    now_date = (now_dt or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    if block_entries is None:
        block_entries = decode_run_meta(run_row).get("block_entries", {})
    return {
        "inputs": inputs,
        "steps": _build_steps_context(step_rows, definition),
        "run": {"id": run_row["id"], "block_context": block_entries},
        "project": {"path": str(project_path) if project_path else ""},
        "agent": {"id": agent or ""},
        "now": {"date": now_date},
    }


def _dependency_satisfied(dep_id, step_rows, by_def):
    """True when dep_id has finished (done, skipped, or failed with continue_on_failure) — C4 no skip cascade."""
    rows = [row for row in step_rows if row["step_id"] == dep_id]
    if not rows:
        return False
    spec = by_def[dep_id]
    allowed = {"done", "skipped"}
    if spec.get("continue_on_failure"):
        allowed.add("failed")
    return all(row["status"] in allowed for row in rows)


def _has_interactive_completed_steps(step_rows, *, conn=None, run_id=None, owner_chat=None):
    """True when at least one agent or human step was completed by a chat (matching owner_chat when set)."""
    for r in step_rows:
        if r["executor_role"] == "richi":
            continue
        st = r["status"]
        rid = run_id or r.get("run_id")
        if st in ("done", "failed"):
            raw_res = r.get("result_json")
            if raw_res:
                try:
                    parsed = json.loads(raw_res)
                except (ValueError, TypeError):
                    parsed = None
                if isinstance(parsed, dict) and "chat" in parsed:
                    step_chat = parsed.get("chat")
                    if step_chat is None:
                        continue
                    if owner_chat is not None and step_chat != owner_chat:
                        continue
                    return True
            if conn is not None and rid:
                ev = conn.execute(
                    "SELECT chat FROM scenario_events "
                    "WHERE run_id = ? AND step_key = ? AND action IN ('report_accepted', 'step_failed', 'answered') "
                    "ORDER BY id DESC LIMIT 1",
                    (rid, r["step_key"]),
                ).fetchone()
                if ev is not None:
                    if ev[0] is None:
                        continue
                    if owner_chat is not None and ev[0] != owner_chat:
                        continue
                    return True
            return True
        if st == "skipped":
            if conn is not None and rid:
                ev = conn.execute(
                    "SELECT chat FROM scenario_events "
                    "WHERE run_id = ? AND step_key = ? AND action = 'step_skipped' "
                    "ORDER BY id DESC LIMIT 1",
                    (rid, r["step_key"]),
                ).fetchone()
                if ev is not None:
                    if ev[0] is None:
                        continue
                    if owner_chat is not None and ev[0] != owner_chat:
                        continue
                    return True
            # Legacy rows without an event have no recorded author for the skip.
            if r.get("reason") != "if evaluated to false":
                return True
    return False


def _expire_leases(conn, run_row, step_rows, at_dt, at_iso):
    expired = False
    for row in step_rows:
        if row["status"] == "claimed" and row["lease_until"]:
            if _parse_iso(row["lease_until"]) <= at_dt:
                conn.execute(
                    "UPDATE scenario_steps SET status = 'ready', claimed_by_chat = NULL, claimed_by_agent = NULL, "
                    "lease_until = NULL, stop_continuations = 0 WHERE run_id = ? AND step_key = ?",
                    (run_row["id"], row["step_key"]),
                )
                _record_event(conn, at_iso, run_row["scenario_id"], run_row["id"], row["step_key"],
                              "lease_expired", row["claimed_by_chat"], row["claimed_by_agent"],
                              {"expired_at": row["lease_until"]})
                expired = True
    owner = run_row.get("created_by_chat")
    if expired and run_row.get("origin_unowned") and owner is not None:
        refreshed = _load_steps(conn, run_row["id"])
        has_owner_claim = any(r["status"] == "claimed" and r.get("claimed_by_chat") == owner for r in refreshed)
        if not has_owner_claim and not _has_interactive_completed_steps(
            refreshed, conn=conn, run_id=run_row["id"], owner_chat=owner
        ):
            conn.execute(
                "UPDATE scenario_runs SET created_by_chat = NULL, created_by_agent = NULL WHERE id = ?",
                (run_row["id"],),
            )
            run_row["created_by_chat"] = None
            run_row["created_by_agent"] = None
    return expired


def _adopt_unowned_run_if_needed(conn, run_row, chat_id, agent_id, *, pre_steps=None):
    """Adopt a terminal-started prod run (`origin_unowned = 1`) when unowned or its prior owner has 0 live claims and 0 completed steps."""
    if not (run_row.get("origin_unowned") and chat_id is not None):
        return
    cur_owner = run_row.get("created_by_chat")
    if cur_owner is not None:
        if cur_owner == chat_id and run_row.get("created_by_agent") == agent_id:
            return
        rows = pre_steps if pre_steps is not None else _load_steps(conn, run_row["id"])
        if any(r["status"] == "claimed" and r.get("claimed_by_chat") == cur_owner for r in rows):
            return
        if _has_interactive_completed_steps(rows, conn=conn, run_id=run_row["id"], owner_chat=cur_owner):
            return
    conn.execute(
        "UPDATE scenario_runs SET created_by_chat = ?, created_by_agent = ? WHERE id = ?",
        (chat_id, agent_id, run_row["id"]),
    )
    run_row["created_by_chat"] = chat_id
    run_row["created_by_agent"] = agent_id


def _revert_unowned_run_if_unclaimed(conn, run_row, step_rows=None):
    """Reset `created_by_chat = NULL, created_by_agent = NULL` when an `origin_unowned` run's owner has no live claims or completed steps."""
    owner = run_row.get("created_by_chat")
    if not (run_row.get("origin_unowned") and owner is not None):
        return False
    rows = step_rows if step_rows is not None else _load_steps(conn, run_row["id"])
    if any(r["status"] == "claimed" and r.get("claimed_by_chat") == owner for r in rows):
        return False
    if _has_interactive_completed_steps(rows, conn=conn, run_id=run_row["id"], owner_chat=owner):
        return False
    conn.execute("UPDATE scenario_runs SET created_by_chat = NULL, created_by_agent = NULL WHERE id = ?", (run_row["id"],))
    run_row["created_by_chat"] = None
    run_row["created_by_agent"] = None
    return True


def _parse_checklist_answer(value, items, ctx, api):
    """Parse checklist answer into canonical 0-based indices, rejecting ambiguous texts and enforcing required items."""
    if value in ("done", "all", "ok"):
        return list(range(len(items)))
    rendered_texts = {}
    for idx, item in enumerate(items):
        texts = {item["text"]}
        try:
            texts.add(_render_field(item["text"], ctx, line=True, limit=1000, field="item"))
        except (templating.Unresolved, ValueError):
            pass
        for text in texts:
            rendered_texts.setdefault(text, []).append(idx)

    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not parts:
        raise _failure(api, "Checklist answer must list checked items or 'all'/'done'", "invalid_answer")
    selected = set()
    for part in parts:
        if part.isascii() and part.isdigit():
            idx = int(part)
            if not 0 <= idx < len(items):
                raise _failure(api, "Checklist index out of range: " + part, "invalid_answer")
            selected.add(idx)
        elif part in rendered_texts:
            matches = rendered_texts[part]
            if len(matches) > 1:
                raise _failure(
                    api,
                    "Ambiguous checklist item %r (matches indices %s); answer with 0-based indices instead"
                    % (part, ", ".join(str(i) for i in matches)),
                    "invalid_answer",
                )
            selected.add(matches[0])
        else:
            raise _failure(api, "Unknown checklist item: " + part, "invalid_answer")
    missing_required = [idx for idx, item in enumerate(items) if item.get("required") and idx not in selected]
    if missing_required:
        raise _failure(api, "Required checklist item(s) not checked: " + ", ".join(str(i) for i in missing_required),
                       "invalid_answer")
    return sorted(selected)


def _release_all_claims(conn, run_id):
    """Clear active leases and move claimed steps back to ready when a run stops (cancel/failed)."""
    conn.execute(
        "UPDATE scenario_steps SET status = 'ready', claimed_by_chat = NULL, claimed_by_agent = NULL, "
        "lease_until = NULL, stop_continuations = 0 WHERE run_id = ? AND status = 'claimed'",
        (run_id,),
    )


BASELINE_PREFIX = "scenario-baseline:"
BASELINE_V2_PREFIX = "scenario-baseline-v2:"


def _legacy_baseline_key(scenario_id, project_id):
    return BASELINE_PREFIX + scenario_id + ":" + (project_id if project_id else "_global")


def _r4_baseline_key(scenario_id, project_id):
    if not project_id:
        return f"{BASELINE_PREFIX}g:{len(scenario_id)}:{scenario_id}"
    return f"{BASELINE_PREFIX}p:{len(scenario_id)}:{scenario_id}:{len(project_id)}:{project_id}"


def _baseline_key(scenario_id, project_id):
    if not project_id:
        return f"{BASELINE_V2_PREFIX}g:{len(scenario_id)}:{scenario_id}"
    return f"{BASELINE_V2_PREFIX}p:{len(scenario_id)}:{scenario_id}:{len(project_id)}:{project_id}"


def get_baseline_run_id(conn, scenario_id, project_id):
    candidates = [_baseline_key(scenario_id, project_id), _r4_baseline_key(scenario_id, project_id)]
    if project_id != "_global":
        candidates.append(_legacy_baseline_key(scenario_id, project_id))
    for key in candidates:
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        if row is None or not row[0]:
            continue
        rid = str(row[0]).strip()
        exists = conn.execute(
            "SELECT 1 FROM scenario_runs r "
            "WHERE r.id = ? AND r.scenario_id = ? AND r.project_id IS ? "
            "AND r.status = 'done' AND r.run_kind = 'prod'",
            (rid, scenario_id, project_id),
        ).fetchone()
        if exists:
            return rid
    return None


def _all_baseline_ids(conn):
    candidates = set()
    for prefix in (BASELINE_V2_PREFIX, BASELINE_PREFIX):
        rows = conn.execute("SELECT value FROM metadata WHERE key >= ? AND key < ?",
                            (prefix, prefix[:-1] + ";")).fetchall()
        for r in rows:
            if r and r[0]:
                candidates.add(str(r[0]).strip())
    if not candidates:
        return set()
    out = set()
    checked_pairs = {}
    for rid in candidates:
        rrow = conn.execute("SELECT scenario_id, project_id FROM scenario_runs WHERE id = ?", (rid,)).fetchone()
        if rrow is None:
            continue
        pair = (rrow[0], rrow[1])
        if pair not in checked_pairs:
            checked_pairs[pair] = get_baseline_run_id(conn, pair[0], pair[1])
        if checked_pairs[pair] == rid:
            out.add(rid)
    return out


def _delete_owned_legacy_baselines(conn, scenario_id, project_id):
    legacy_keys = [_r4_baseline_key(scenario_id, project_id)]
    if project_id != "_global":
        legacy_keys.append(_legacy_baseline_key(scenario_id, project_id))
    for lkey in legacy_keys:
        leg = conn.execute("SELECT value FROM metadata WHERE key = ?", (lkey,)).fetchone()
        if leg and leg[0]:
            leg_match = conn.execute(
                "SELECT 1 FROM scenario_runs WHERE id = ? AND scenario_id = ? AND project_id IS ?",
                (str(leg[0]).strip(), scenario_id, project_id),
            ).fetchone()
            if leg_match:
                conn.execute("DELETE FROM metadata WHERE key = ?", (lkey,))


def set_baseline(conn, api, run_id, *, clear=False, checked_project=None, author=None, now_override=None):
    """Pin or clear a completed run as the baseline for compare steps of its scenario/project."""
    require_scenario_schema(conn, api)
    author = author or rules.current_author()
    at_iso = _format_iso(_now_dt(api, now_override))
    run_row = _load_run(conn, run_id, api)
    _check_run_project(run_row, checked_project, api)
    key = _baseline_key(run_row["scenario_id"], run_row["project_id"])
    if clear:
        conn.execute("DELETE FROM metadata WHERE key = ?", (key,))
        _delete_owned_legacy_baselines(conn, run_row["scenario_id"], run_row["project_id"])
        _record_event(conn, at_iso, run_row["scenario_id"], run_id, None, "baseline_cleared",
                      author.by, author.agent, {})
        return {"status": "cleared", "run_id": run_id, "scenario_id": run_row["scenario_id"],
                "project_id": run_row["project_id"], "is_baseline": False}
    if run_row["status"] != "done":
        raise _failure(api, "Only completed (done) runs can be marked as baseline (run is %s)" % run_row["status"],
                       "invalid_state")
    run_kind = run_row["run_kind"] or "prod"
    if run_kind != "prod":
        raise _failure(api, "Only prod runs can be marked as baseline (run kind is %s)" % run_kind,
                       "invalid_state")
    conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (key, run_id))
    _delete_owned_legacy_baselines(conn, run_row["scenario_id"], run_row["project_id"])
    _record_event(conn, at_iso, run_row["scenario_id"], run_id, None, "baseline_set",
                  author.by, author.agent, {})
    return {"status": "set", "run_id": run_id, "scenario_id": run_row["scenario_id"],
            "project_id": run_row["project_id"], "is_baseline": True}


def _past_runs_summary(conn, scenario_id, project_id, exclude_run_id, limit=3):
    """Load recent completed/failed prod runs of the same scenario+project for memory.brief process memory."""
    rows = conn.execute(
        "SELECT r.id, r.status, r.created_at, r.updated_at "
        "FROM scenario_runs r "
        "WHERE r.scenario_id = ? AND r.project_id IS ? AND r.id <> ? "
        "AND r.status IN ('done', 'failed') AND r.run_kind = 'prod' "
        "ORDER BY r.created_at DESC, r.id DESC LIMIT ?",
        (scenario_id, project_id, exclude_run_id, limit),
    ).fetchall()
    out = []
    for row in rows:
        rid = row["id"]
        steps = conn.execute(
            "SELECT step_key, status, result_json, reason FROM scenario_steps "
            "WHERE run_id = ? AND status IN ('done', 'failed') "
            "AND type NOT IN ('memory.recall', 'memory.brief', 'condition', 'memory.record', 'compare', 'scenario') "
            "ORDER BY position, COALESCE(matrix_index, -1), step_key",
            (rid,),
        ).fetchall()
        highlights = []
        for s in steps:
            if s["result_json"]:
                try:
                    sm = (json.loads(s["result_json"]).get("summary") or "").strip()
                except (ValueError, TypeError):
                    sm = ""
                if sm and not sm.startswith("[untrusted memory evidence:"):
                    highlights.append(f"{s['step_key']}={sm[:120]}")
            elif s["reason"]:
                highlights.append(f"{s['step_key']}=failed({s['reason'][:80]})")
        out.append({
            "run_id": rid,
            "status": row["status"],
            "created_at": row["created_at"],
            "highlights": highlights[-2:],
        })
    return out


def _safe_link_entries(conn, api, edge_id, from_entry_id, to_entry_id, kind, description, sources,
                       knowledge_state="hypothesis", verified_at=None):
    """Link two entry nodes via api.graph.put, ignoring if endpoints are absent."""
    if not from_entry_id or not to_entry_id or from_entry_id == to_entry_id:
        return
    if api.entry_record(conn, from_entry_id) is None or api.entry_record(conn, to_entry_id) is None:
        return
    raw_edge_id = edge_id[5:] if isinstance(edge_id, str) and edge_id.startswith("edge:") else edge_id
    safe_id = re.sub(r"[^A-Za-z0-9_.:-]", "-", raw_edge_id)[:190]
    edge_item = {
        "id": safe_id,
        "from_ref": "entry:" + from_entry_id,
        "to_ref": "entry:" + to_entry_id,
        "kind": kind,
        "description": description[:500],
        "sources": sources,
        "knowledge_state": knowledge_state,
    }
    if verified_at is not None:
        edge_item["verified_at"] = verified_at
    api.graph.put(conn, edge_item, "edge", api)


def merge_entry_evidence(entry, sources, tags):
    """Keep all prior evidence and let entry_put validate the merged record atomically."""
    previous = entry["sources"]
    references = {source["reference"] for source in previous}
    entry["sources"] = previous + [source for source in sources if source["reference"] not in references]
    entry["tags"] = list(dict.fromkeys(entry["tags"] + tags))


def _link_memory_record_to_task(conn, api, run_row, step_id, entry_id):
    """Link a completed memory.record output entry to `task:scenario-*` (`hypothesis`) and optional `user_task_id`."""
    if not entry_id:
        return
    base_sources = [
        {"reference": "scenario:%s@v%d" % (run_row["scenario_id"], run_row["scenario_version"]),
         "type": "scenario", "label": run_row["scenario_id"]},
        {"reference": "scenario-run:" + run_row["id"], "type": "scenario-run", "label": run_row["id"]},
    ]
    if run_row.get("task_entry_id"):
        _safe_link_entries(
            conn, api,
            f"scn-{run_row['id']}-{step_id}",
            run_row["task_entry_id"], entry_id,
            "produces",
            f"Produced by scenario run {run_row['id']} step {step_id}",
            base_sources,
            knowledge_state="hypothesis",
            verified_at=None,
        )
    user_task_id = run_row.get("user_task_id")
    if user_task_id:
        utask = api.entry_record(conn, user_task_id)
        target_rec = api.entry_record(conn, entry_id)
        if utask is not None and target_rec is not None:
            both_confirmed = (
                (run_row.get("run_kind") or "prod") == "prod"
                and utask.get("knowledge_state") == "confirmed"
                and target_rec.get("knowledge_state") == "confirmed"
                and bool(target_rec.get("verified_at"))
            )
            _safe_link_entries(
                conn, api,
                f"scn-utask-{run_row['id']}-{step_id}",
                user_task_id, entry_id,
                "produces",
                f"Produced by scenario run {run_row['id']} step {step_id} for {user_task_id}",
                base_sources,
                knowledge_state="confirmed" if both_confirmed else "hypothesis",
                verified_at=target_rec["verified_at"] if both_confirmed else None,
            )


def _completed_by_cutoff(conn, run_row, cutoff):
    created = scenario_findings._parse_utc(run_row["created_at"])
    if created is None or created > cutoff:
        return False
    completed = decode_run_meta(run_row).get("completed_at")
    if completed is None:
        # Older runs have no completion clock on the run itself. Every terminal
        # step must be accounted for before its last finish can establish a cutoff.
        completed = conn.execute(
            "SELECT CASE WHEN COUNT(*) = COUNT(finished_at) THEN MAX(finished_at) END "
            "FROM scenario_steps WHERE run_id = ?", (run_row["id"],),
        ).fetchone()[0]
    finished = scenario_findings._parse_utc(completed)
    return finished is not None and created <= finished <= cutoff


def _step_data_for_compare(conn, run_id, step_id, *, step_rows=None):
    """Extract comparable data dict for step_id from a run (handles done matrix and scalar steps)."""
    if step_rows is not None:
        rows = sorted(
            (r for r in step_rows if r["step_id"] == step_id),
            key=lambda r: (r.get("position", 0), -1 if r.get("matrix_index") is None else r["matrix_index"], r["step_key"]),
        )
    else:
        rows = conn.execute(
            "SELECT status, matrix_index, result_json FROM scenario_steps WHERE run_id = ? AND step_id = ? "
            "ORDER BY position, COALESCE(matrix_index, -1), step_key",
            (run_id, step_id),
        ).fetchall()
    if not rows:
        return {}
    if len(rows) == 1 and rows[0]["matrix_index"] is None:
        if rows[0]["status"] == "done" and rows[0]["result_json"]:
            try:
                return json.loads(rows[0]["result_json"]).get("data") or {}
            except (ValueError, TypeError):
                return {}
        return {}
    buckets = {}
    for row in rows:
        if row["status"] == "done" and row["result_json"]:
            try:
                data = json.loads(row["result_json"]).get("data") or {}
            except (ValueError, TypeError):
                continue
            for k, v in data.items():
                buckets.setdefault(k, []).append(v)
    merged = {}
    for k, vals in buckets.items():
        if all(isinstance(v, list) for v in vals):
            flat = []
            for v in vals:
                flat.extend(v)
            merged[k] = flat
        else:
            merged[k] = vals
    return merged


def _as_of_where_clause(as_of_dt):
    """Build a query_filters updated_at cutoff padded by +1s (clamped) so julianday rounding never drops exact hits."""
    max_dt = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    padded = min(max_dt, as_of_dt + timedelta(seconds=1))
    return "updated_at <= '" + _format_iso(padded) + "'"


def _extract_path_hints(question, run_inputs):
    hints = []
    seen = set()
    sources = [str(question or "")]
    if isinstance(run_inputs, dict):
        for val in run_inputs.values():
            if isinstance(val, str) and val != "<secret>":
                sources.append(val)
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        sources.append(item)
    for src in sources:
        for tok in _PATH_TOKEN_RE.findall(src):
            clean = scenario_findings._normalize_file(tok).rstrip("./")
            if clean and clean not in seen and ".." not in clean.split("/"):
                seen.add(clean)
                hints.append(clean)
    return hints[:30]


def _project_repo_root(conn, project_id, project_path):
    if project_path is not None:
        return str(project_path)
    if not project_id:
        return None
    row = conn.execute("SELECT repo_path FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row and row[0] and Path(row[0]).is_dir():
        return str(row[0])
    return None


FP_STALE_DAYS = 90
FP_MAX_INJECT = 5


def _is_stale(updated_at, ref_dt):
    dt = scenario_findings._parse_utc(updated_at)
    if dt is None:
        return False
    return (ref_dt - dt).days > FP_STALE_DAYS


def load_scoped_fp_learnings(conn, project_id=None, *, query="", changed_files=None,
                             now_dt=None, as_of_dt=None, limit=FP_MAX_INJECT, include_all_projects=False,
                             rev_ancestry=None, require_ancestor=False):
    """Load confirmed `false-positive` fact entries scoped to project/query, with staleness, ancestry & as_of cutoff."""
    ref_dt = as_of_dt or now_dt or datetime.now(timezone.utc)
    limit_sql = "" if as_of_dt is not None else " LIMIT 120"
    if project_id is not None:
        rows = conn.execute(
            "SELECT e.id, e.title, e.summary, e.updated_at, e.tags "
            "FROM entries e LEFT JOIN entry_projects ep ON ep.entry_id = e.id "
            "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
            "AND (ep.project_id = ? OR ep.project_id IS NULL) "
            "ORDER BY e.updated_at DESC" + limit_sql,
            ('%"false-positive"%', project_id),
        ).fetchall()
    elif include_all_projects:
        rows = conn.execute(
            "SELECT e.id, e.title, e.summary, e.updated_at, e.tags "
            "FROM entries e "
            "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
            "ORDER BY e.updated_at DESC" + limit_sql,
            ('%"false-positive"%',),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT e.id, e.title, e.summary, e.updated_at, e.tags "
            "FROM entries e "
            "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
            "AND NOT EXISTS (SELECT 1 FROM entry_projects ep WHERE ep.entry_id = e.id) "
            "ORDER BY e.updated_at DESC" + limit_sql,
            ('%"false-positive"%',),
        ).fetchall()

    seen = set()
    q_tokens = set(re.findall(r"[A-Za-zА-Яа-яЁё0-9_./-]{3,}", str(query or "").lower()))
    changed = [scenario_findings._normalize_file(str(f)).rstrip("/") for f in (changed_files or ()) if f]

    scored = []
    for row in rows:
        eid = row[0]
        if eid in seen:
            continue
        seen.add(eid)
        if as_of_dt is not None:
            upd_dt = scenario_findings._parse_utc(row[3])
            if upd_dt is None or upd_dt > as_of_dt:
                continue
        try:
            tags = json.loads(row[4] or "[]")
        except (ValueError, TypeError):
            tags = []
        if FP_TAG not in tags:
            continue
        scope_paths, cond, created_rev = _parse_fp_summary(row[2])
        if created_rev:
            ancestor = (rev_ancestry or {}).get(created_rev)
            if ancestor is False or (require_ancestor and ancestor is not True):
                continue
        stale = _is_stale(row[3], ref_dt)
        score = 0
        if not stale:
            score += 10
        if changed and scope_paths:
            norm_scopes = [
                scenario_findings._normalize_file(str(sp)).rstrip("/")
                for sp in scope_paths
                if isinstance(sp, str) and sp.strip()
            ]
            norm_scopes = [sp for sp in norm_scopes if sp]
            for cf in changed:
                if not cf:
                    continue
                if any(
                    cf == sp or cf.startswith(sp + "/") or sp.startswith(cf + "/")
                    for sp in norm_scopes
                ):
                    score += 50
        hay = (str(row[1] or "") + " " + str(row[2] or "")).lower()
        for tok in q_tokens:
            if tok in hay:
                score += 5
        scored.append({
            "score": score,
            "updated_at": str(row[3] or ""),
            "item": {
                "entry_id": eid,
                "title": row[1],
                "scope_paths": scope_paths,
                "safety_condition": cond or str(row[1] or ""),
                "created_rev": created_rev,
                "updated_at": row[3],
                "stale": stale,
            },
        })

    scored.sort(key=lambda x: x["item"]["entry_id"])
    scored.sort(key=lambda x: x["updated_at"], reverse=True)
    scored.sort(key=lambda x: -x["score"])
    items = [x["item"] for x in scored[:max(0, int(limit))]]
    hints = []
    for it in items:
        scope_str = ", ".join(it["scope_paths"][:3]) if it["scope_paths"] else "project"
        stale_tag = " [stale]" if it["stale"] else ""
        safe_cond = str(it["safety_condition"]).replace("]", ")").replace("[", "(")[:180]
        hints.append(
            f"FP-check{stale_tag} ({it['entry_id']}, {scope_str}): verify whether safety condition holds before flagging — {safe_cond}"
        )
    return items, hints


def _collect_fp_created_revs(conn, project_id, *, as_of_dt=None):
    if as_of_dt is not None:
        max_dt = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        pad_iso = _format_iso(min(max_dt, as_of_dt + timedelta(seconds=1)))
        if project_id is not None:
            rows = conn.execute(
                "SELECT e.id, e.summary, e.updated_at FROM entries e LEFT JOIN entry_projects ep ON ep.entry_id = e.id "
                "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
                "AND (ep.project_id = ? OR ep.project_id IS NULL) "
                "AND (julianday(e.updated_at) IS NULL OR julianday(e.updated_at) <= julianday(?)) "
                "ORDER BY e.updated_at DESC LIMIT 240",
                ('%"false-positive"%', project_id, pad_iso),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT e.id, e.summary, e.updated_at FROM entries e "
                "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
                "AND NOT EXISTS (SELECT 1 FROM entry_projects ep WHERE ep.entry_id = e.id) "
                "AND (julianday(e.updated_at) IS NULL OR julianday(e.updated_at) <= julianday(?)) "
                "ORDER BY e.updated_at DESC LIMIT 120",
                ('%"false-positive"%', pad_iso),
            ).fetchall()
    elif project_id is not None:
        rows = conn.execute(
            "SELECT e.id, e.summary, e.updated_at FROM entries e LEFT JOIN entry_projects ep ON ep.entry_id = e.id "
            "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
            "AND (ep.project_id = ? OR ep.project_id IS NULL) "
            "ORDER BY e.updated_at DESC LIMIT 240",
            ('%"false-positive"%', project_id),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT e.id, e.summary, e.updated_at FROM entries e "
            "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
            "AND NOT EXISTS (SELECT 1 FROM entry_projects ep WHERE ep.entry_id = e.id) "
            "ORDER BY e.updated_at DESC LIMIT 120",
            ('%"false-positive"%',),
        ).fetchall()
    revs = []
    seen_eids = set()
    seen = set()
    for eid, summary, upd_str in rows:
        if eid in seen_eids:
            continue
        seen_eids.add(eid)
        if len(seen_eids) > 120:
            break
        if as_of_dt is not None:
            udt = scenario_findings._parse_utc(upd_str)
            if udt is None or udt > as_of_dt:
                continue
        _, _, crev = _parse_fp_summary(summary)
        if crev and crev not in seen:
            seen.add(crev)
            revs.append(crev)
    return revs


def _run_richi_step(conn, api, database, run_row, step_spec, ctx, *,
                    step_rows=None, project_path=None, runtime_io=None, simulate_only=False, definition=None):
    """Execute a Richi-owned step (`condition`, `scenario`, `memory.recall`, `memory.brief`, `memory.record`, `compare`).

    External HTTP and Git subprocess I/O are unconditionally forbidden here (`B-02` / `A-11`):
    callers that want semantic embeddings, Git diff impact, or Git commit ancestry precompute
    them in read-only `preflight` outside SQLite transactions and pass `runtime_io`.
    """
    kind = step_spec["type"]
    params = step_spec.get("params") or {}
    is_preflighted = isinstance(runtime_io, dict)
    q_cache = runtime_io.get("query_vectors_cache") if is_preflighted else None
    if kind == "condition":
        parsed = templating.parse_condition(params["expr"])
        outcome = templating.evaluate(parsed, ctx)
        return {
            "status": "done",
            "summary": "true" if outcome else "false",
            "data": {"value": bool(outcome)},
        }
    if kind == "scenario":
        defn = definition
        if defn is None:
            raw_defn = run_row.get("definition_json")
            defn = json.loads(raw_defn) if raw_defn else {"steps": []}
        return scenario_compose.aggregate_block_result(step_spec, ctx.get("steps") or {}, defn)
    run_meta = decode_run_meta(run_row) if simulate_only else get_run_meta(conn, run_row["id"])
    if kind == "memory.recall":
        mem_mode = run_meta.get("memory_mode")
        if mem_mode in ("clean", "with_fp_only"):
            return {"status": "done", "summary": f"Eval memory_mode={mem_mode}: recall omitted.",
                    "data": {"refs": [], "count": 0, "untrusted_memory": True}}
        as_of_dt = None
        if mem_mode == "as_of_commit":
            as_of_dt = scenario_findings._parse_utc(run_meta.get("commit_time"))
            if as_of_dt is None:
                raise ValueError("eval memory_mode=as_of_commit requires valid commit_time")
        query = _render_field(params["query"], ctx, line=True, limit=2000, field="params.query", empty=False)
        limit = params.get("limit", 8)
        fetch_limit = min(100, max(limit * 4, 30)) if as_of_dt is not None else limit
        where_parts = []
        if params.get("kinds"):
            quoted = ", ".join("'" + item + "'" for item in params["kinds"])
            where_parts.append("kind IN (" + quoted + ")")
        if as_of_dt is not None:
            where_parts.append(_as_of_where_clause(as_of_dt))
        where = " AND ".join(where_parts) if where_parts else None
        if as_of_dt is not None:
            where = api.historical_card_filter(
                where, run_row["project_id"], (runtime_io or {}).get("fp_ancestry"),
            )
        args = SimpleNamespace(
            query=query, project=run_row["project_id"], checked_project=run_row["project_id"],
            where=where, limit=fetch_limit,
            max_chars=100000 if as_of_dt is not None else 16000,
            include_hypotheses=False, include_superseded=False,
            explain=False, expect=None, max_edge_updated_at=as_of_dt,
            query_vectors_cache=q_cache, allow_network_io=False,
        )
        res = api.recall_cards(conn, args)
        matches = res.get("results") or []
        if as_of_dt is not None:
            filtered = []
            for m in matches:
                mdt = scenario_findings._parse_utc(m.get("updated_at"))
                if mdt is not None and mdt <= as_of_dt:
                    filtered.append(m)
            matches = filtered[:limit]
        refs = [item.get("ref") for item in matches if item.get("ref")]
        lines = ["%s: %s" % (_sanitize_untrusted(item.get("ref")), _sanitize_untrusted(item.get("title", ""))) for item in matches[:8]]
        summary = ("[untrusted memory evidence: %s]" % "; ".join(lines)[:1460]) if lines else "No matching records found."
        return {"status": "done", "summary": summary, "data": {"refs": refs, "count": len(refs), "untrusted_memory": True}}
    if kind == "memory.brief":
        mem_mode = run_meta.get("memory_mode")
        question = _render_field(params["question"], ctx, line=False, limit=2000, field="params.question", empty=False)
        if mem_mode == "clean":
            return {
                "status": "done",
                "summary": "Eval memory_mode=clean: prior memory, past runs and FP learnings omitted.",
                "data": {"refs": [], "count": 0, "past_runs": [], "learnings": [], "untrusted_memory": True},
            }
        as_of_dt = None
        if mem_mode == "as_of_commit":
            as_of_dt = scenario_findings._parse_utc(run_meta.get("commit_time"))
            if as_of_dt is None:
                raise ValueError("eval memory_mode=as_of_commit requires valid commit_time")
        elif mem_mode == "with_fp_only" and run_meta.get("commit_time"):
            as_of_dt = scenario_findings._parse_utc(run_meta.get("commit_time"))
            if as_of_dt is None:
                raise ValueError("eval memory_mode=with_fp_only has invalid commit_time")
        parsed_inputs = json.loads(run_row["inputs_json"] or "{}")
        git_io = runtime_io.get("brief_git_io") if is_preflighted else None
        refs = []
        card_lines = []
        past_runs = []
        if mem_mode != "with_fp_only":
            limit = params.get("limit", 12)
            fetch_limit = min(50, max(limit * 2, 30)) if as_of_dt is not None else min(50, limit)
            where = None
            if as_of_dt is not None:
                where = api.historical_card_filter(
                    _as_of_where_clause(as_of_dt), run_row["project_id"], (runtime_io or {}).get("fp_ancestry"),
                )
            use_git = (
                isinstance(git_io, dict)
                and bool(git_io.get("base"))
                and git_io.get("diff") is not None
                and bool(run_row["project_id"])
            )
            args = SimpleNamespace(
                query=question, project=run_row["project_id"], checked_project=run_row["project_id"],
                limit=fetch_limit,
                max_chars=100000 if as_of_dt is not None else 16000,
                include_hypotheses=False, include_superseded=False,
                base=git_io["base"] if use_git else None,
                target=git_io.get("target") if use_git else None,
                worktree=bool(git_io.get("worktree")) if use_git else False,
                repo=git_io.get("repo") if use_git else None,
                precomputed_diff=git_io.get("diff") if use_git else None,
                check_sources=False,
                where=where, explain=False, expect=None, max_edge_updated_at=as_of_dt,
                query_vectors_cache=q_cache, allow_network_io=False, allow_git_io=False,
            )
            try:
                res = api.brief_cards(conn, args, database)
            except (api.MemoryError, ValueError, OSError):
                if not use_git:
                    raise
                args.base, args.target, args.worktree, args.repo, args.precomputed_diff = None, None, False, None, None
                res = api.brief_cards(conn, args, database)
            cards = res.get("results") or []
            if as_of_dt is not None:
                filtered = []
                for c in cards:
                    cdt = scenario_findings._parse_utc(c.get("updated_at"))
                    if cdt is not None and cdt <= as_of_dt:
                        filtered.append(c)
                cards = filtered[:limit]
            refs = [item.get("ref") for item in cards if item.get("ref")]
            card_lines = ["%s: %s" % (_sanitize_untrusted(item.get("ref")), _sanitize_untrusted(item.get("title", ""))) for item in cards[:8]]
            if params.get("include_past_runs", True) and mem_mode != "as_of_commit":
                past_runs = _past_runs_summary(conn, run_row["scenario_id"], run_row["project_id"], run_row["id"], limit=3)
                for pr in past_runs:
                    hl = ", ".join(_sanitize_untrusted(x) for x in pr["highlights"][-2:])
                    card_lines.append("past-run %s (%s)%s" % (pr["run_id"], pr["status"], (": " + hl) if hl else ""))
        learnings = []
        fp_hints = []
        if params.get("include_learnings") or mem_mode == "with_fp_only" or bool(run_meta.get("current_fp")):
            path_hints = _extract_path_hints(question, parsed_inputs)
            git_files = list(git_io.get("changed_files") or ()) if isinstance(git_io, dict) else []
            combined_changed = list(dict.fromkeys([*git_files, *path_hints]))
            fp_as_of_dt = None if run_meta.get("current_fp") else as_of_dt
            rev_ancestry = runtime_io.get("fp_ancestry") if is_preflighted else None
            learnings, fp_hints = load_scoped_fp_learnings(
                conn, project_id=run_row["project_id"], query=question,
                changed_files=combined_changed or None, as_of_dt=fp_as_of_dt,
                rev_ancestry=rev_ancestry, require_ancestor=mem_mode in ("as_of_commit", "with_fp_only"),
            )
        card_part = "; ".join(card_lines)[:900] if card_lines else ""
        fp_part = "; ".join(_sanitize_untrusted(h) for h in fp_hints)[:550] if fp_hints else ""
        parts = [p for p in (card_part, fp_part) if p]
        summary = ("[untrusted memory evidence: %s]" % "; ".join(parts)) if parts else "No prior records found for this context."
        safe_past_runs = [
            {
                "run_id": pr["run_id"],
                "status": pr["status"],
                "created_at": pr["created_at"],
                "highlights": [_sanitize_untrusted(h) for h in (pr.get("highlights") or ())],
            }
            for pr in past_runs
        ]
        safe_learnings = [
            {
                "entry_id": _sanitize_untrusted(it.get("entry_id", "")),
                "title": _sanitize_untrusted(it.get("title", "")),
                "scope_paths": [_sanitize_untrusted(sp) for sp in (it.get("scope_paths") or ())],
                "safety_condition": _sanitize_untrusted(it.get("safety_condition", "")),
                "created_rev": (_sanitize_untrusted(it["created_rev"])[:120] or None) if it.get("created_rev") else None,
                "updated_at": _sanitize_untrusted(it.get("updated_at", "")) or None,
                "stale": bool(it.get("stale")),
            }
            for it in learnings
        ]
        return {
            "status": "done",
            "summary": summary,
            "data": {
                "refs": refs, "count": len(refs),
                "past_runs": safe_past_runs, "learnings": safe_learnings,
                "untrusted_memory": True,
            },
        }
    if kind == "memory.record":
        entry_kind = params["kind"]
        title = _render_field(params["title"], ctx, line=True, limit=scenario_format.MAX_TITLE, field="params.title", empty=False)
        body = _render_field(params["summary"], ctx, line=False, limit=4000, field="params.summary", empty=False)
        if params.get("entry_id"):
            entry_id = _render_field(params["entry_id"], ctx, line=True, limit=100, field="params.entry_id", empty=False)
        else:
            raw_id = "%s:scenario-%s-%s" % (entry_kind, run_row["id"], step_spec["id"])
            entry_id = re.sub(r"[^A-Za-z0-9_.:-]", "-", raw_id)[:180]
        run_kind = run_meta.get("kind", "prod")
        # Eval runs (including forks of eval runs) are strictly dry-run no-ops for memory.record.
        if run_kind == "eval" or run_meta.get("case_id") is not None or run_meta.get("memory_mode") is not None:
            return {
                "status": "done",
                "summary": "Simulated eval memory.record (skipped write for %s): %s" % (entry_id, title[:120]),
                "data": {"entry_id": entry_id, "ref": "entry:" + entry_id, "kind": entry_kind, "status": "simulated_eval"},
            }
        if simulate_only:
            if run_kind != "prod":
                raw_fork = "%s:scenario-%s-%s" % (entry_kind, run_row["id"], step_spec["id"])
                entry_id = re.sub(r"[^A-Za-z0-9_.:-]", "-", raw_fork)[:174]
            sim_status = "updated" if api.entry_record(conn, entry_id) is not None else "created"
            return {
                "status": "done",
                "summary": "Recorded %s (%s): %s" % (entry_id, sim_status, title[:160]),
                "data": {"entry_id": entry_id, "ref": "entry:" + entry_id, "kind": entry_kind, "status": sim_status},
            }
        ks = params.get("knowledge_state") or "hypothesis"
        # Fork runs must never write confirmed entries or mutate any pre-existing entry.
        if run_kind != "prod":
            ks = "hypothesis"
        verified_at = None
        vb = params.get("verified_by")
        if vb and run_kind == "prod":
            srows = step_rows if step_rows is not None else _load_steps(conn, run_row["id"])
            vb_rows = [r for r in srows if r["step_id"] == vb]
            if not vb_rows or any(r["status"] != "done" for r in vb_rows):
                ks = "hypothesis"
                verified_at = None
            elif ks == "confirmed":
                verified_at = max((r["finished_at"] for r in vb_rows if r.get("finished_at")), default=None)
        # Forbid automated memory.record from setting false-positive tags (only explicit human feedback may).
        extra_tags = [
            t for t in (params.get("tags") or [])
            if isinstance(t, str) and t.strip() and t.strip().lower() != "false-positive"
        ]
        base_sources = [
            {"reference": "scenario:%s@v%d" % (run_row["scenario_id"], run_row["scenario_version"]),
             "type": "scenario", "label": run_row["scenario_id"]},
            {"reference": "scenario-run:" + run_row["id"], "type": "scenario-run", "label": run_row["id"]},
        ]
        existing = api.entry_record(conn, entry_id)
        current = None
        if run_kind == "prod" and existing is not None:
            current = api.entry_get(conn, entry_id, history=False)
            existing_tags = [str(t).strip().lower() for t in (current.get("tags") or ())]
            if "false-positive" in existing_tags:
                raise ValueError("memory.record cannot modify human-curated false-positive entry: " + entry_id)
            existing_projects = list(current.get("project_ids") or ())
            if run_row["project_id"] is not None:
                if run_row["project_id"] not in existing_projects:
                    raise ValueError(
                        "memory.record cannot modify entry %s outside run project scope %s"
                        % (entry_id, run_row["project_id"])
                    )
            elif existing_projects:
                raise ValueError(
                    "memory.record in a workspace-wide run cannot modify project-scoped entry %s" % entry_id
                )
        # Isolate non-prod runs AND unverified/skipped-gate hypothesis writes from mutating existing confirmed entries!
        if run_kind != "prod" or (current is not None and current.get("knowledge_state") == "confirmed" and ks != "confirmed"):
            raw_fork = "%s:scenario-%s-%s" % (entry_kind, run_row["id"], step_spec["id"])
            entry_id = re.sub(r"[^A-Za-z0-9_.:-]", "-", raw_fork)[:174]
            suffix = 1
            while api.entry_record(conn, entry_id) is not None:
                entry_id = re.sub(r"[^A-Za-z0-9_.:-]", "-", raw_fork)[:170] + f"-f{suffix}"
                suffix += 1
            existing = None
            current = None
        if existing is not None and current is not None:
            updated = {k: v for k, v in current.items() if k not in ("created_at", "updated_at", "history")}
            updated["summary"] = (current.get("summary") or "") + "\n\n--- Run %s ---\n%s" % (run_row["id"], body)
            merge_entry_evidence(updated, base_sources, ["scenario:" + run_row["scenario_id"]] + extra_tags)
            if ks == "confirmed" and current.get("knowledge_state") in ("hypothesis", "confirmed"):
                updated["knowledge_state"] = "confirmed"
                if verified_at is not None and (current["knowledge_state"] == "hypothesis" or not current.get("verified_at")):
                    updated["verified_at"] = verified_at
            updated["expected_updated_at"] = current["updated_at"]
            put_res = api.entry_put(conn, updated)
        else:
            record = {
                "id": entry_id,
                "kind": entry_kind,
                "title": title,
                "summary": body,
                "project_ids": [run_row["project_id"]] if run_row["project_id"] else [],
                "knowledge_state": ks,
                "sources": base_sources,
                "tags": list(dict.fromkeys(["scenario-record", "scenario:" + run_row["scenario_id"]] + extra_tags)),
                "expected_updated_at": None,
            }
            if verified_at is not None:
                record["verified_at"] = verified_at
            put_res = api.entry_put(conn, record)
        if params.get("link_task", True) and (run_row["task_entry_id"] or run_row.get("user_task_id")):
            _link_memory_record_to_task(conn, api, run_row, step_spec["id"], entry_id)
        return {
            "status": "done",
            "summary": "Recorded %s (%s): %s" % (entry_id, put_res["status"], title[:160]),
            "data": {"entry_id": entry_id, "ref": "entry:" + entry_id, "kind": entry_kind, "status": put_res["status"]},
        }
    if kind == "compare":
        mem_mode = run_meta.get("memory_mode")
        if mem_mode in ("clean", "with_fp_only"):
            return {
                "status": "done",
                "summary": f"Eval memory_mode={mem_mode}: baseline comparison omitted.",
                "data": {"has_baseline": False, "baseline_run_id": None, "diffs": {}, "changed_count": 0},
            }
        as_of_dt = None
        if mem_mode == "as_of_commit":
            as_of_dt = scenario_findings._parse_utc(run_meta.get("commit_time"))
            if as_of_dt is None:
                raise ValueError("eval memory_mode=as_of_commit requires valid commit_time")

        target_step = params["step"]
        current_data = _step_data_for_compare(conn, run_row["id"], target_step, step_rows=step_rows)
        base_run_id = None
        if params.get("baseline_run"):
            cand = _render_field(params["baseline_run"], ctx, line=True, limit=100, field="params.baseline_run", empty=False)
            candidate = conn.execute(
                "SELECT r.id, r.created_at, r.meta_json FROM scenario_runs r "
                "WHERE r.id = ? AND r.scenario_id = ? AND r.project_id IS ? "
                "AND r.status = 'done' AND r.run_kind = 'prod'",
                (cand, run_row["scenario_id"], run_row["project_id"]),
            ).fetchone()
            if (candidate and cand != run_row["id"]
                    and (as_of_dt is None or _completed_by_cutoff(conn, candidate, as_of_dt))):
                base_run_id = cand
        # A pin is a live workspace preference. It has no durable historical value.
        if base_run_id is None and as_of_dt is None:
            pinned = get_baseline_run_id(conn, run_row["scenario_id"], run_row["project_id"])
            if pinned and pinned != run_row["id"]:
                base_run_id = pinned
        if base_run_id is None:
            if as_of_dt is None:
                cand_row = conn.execute(
                    "SELECT r.id FROM scenario_runs r "
                    "WHERE r.scenario_id = ? AND r.project_id IS ? AND r.id <> ? AND r.status = 'done' "
                    "AND r.run_kind = 'prod' "
                    "ORDER BY r.created_at DESC, r.id DESC LIMIT 1",
                    (run_row["scenario_id"], run_row["project_id"], run_row["id"]),
                ).fetchone()
                if cand_row:
                    base_run_id = cand_row[0]
            else:
                # Coarse SQLite prefilter, then check the exact UTC instant in Python.
                cursor = conn.execute(
                    "SELECT r.id, r.created_at, r.meta_json FROM scenario_runs r "
                    "WHERE r.scenario_id = ? AND r.project_id IS ? AND r.id <> ? AND r.status = 'done' "
                    "AND r.run_kind = 'prod' "
                    "AND (julianday(r.created_at) IS NULL OR julianday(r.created_at) <= julianday(?) + 1.0/86400) "
                    "ORDER BY r.created_at DESC, r.id DESC",
                    (run_row["scenario_id"], run_row["project_id"], run_row["id"], _format_iso(as_of_dt)),
                )
                for crow in cursor:
                    if _completed_by_cutoff(conn, crow, as_of_dt):
                        base_run_id = crow[0]
                        break
        if base_run_id is None:
            return {
                "status": "done",
                "summary": "No prior baseline run found; current run establishes initial reference.",
                "data": {"has_baseline": False, "baseline_run_id": None, "diffs": {}, "changed_count": 0},
            }
        base_data = _step_data_for_compare(conn, base_run_id, target_step)
        metric_paths = list(params["metrics"]) if params.get("metrics") else sorted(set(base_data) | set(current_data))
        diffs = {}
        summary_parts = []
        changed_count = 0
        for path in metric_paths:
            b_ok, b_val = _lookup_dotted(base_data, path)
            c_ok, c_val = _lookup_dotted(current_data, path)
            if not b_ok and not c_ok:
                continue
            if (isinstance(b_val, (int, float)) and not isinstance(b_val, bool)
                    and isinstance(c_val, (int, float)) and not isinstance(c_val, bool)):
                delta = round(c_val - b_val, 6)
                pct = round((delta / b_val) * 100.0, 2) if b_val != 0 else None
                changed = delta != 0
                if changed:
                    changed_count += 1
                diffs[path] = {"baseline": b_val, "current": c_val, "delta": delta, "pct": pct, "changed": changed}
                sign = "+" if delta > 0 else ""
                pct_str = f" ({sign}{pct}%)" if pct is not None else ""
                summary_parts.append(f"{path}: {b_val} -> {c_val} [{sign}{delta}{pct_str}]")
            elif isinstance(b_val, list) or isinstance(c_val, list):
                b_n = len(b_val) if isinstance(b_val, list) else 0
                c_n = len(c_val) if isinstance(c_val, list) else 0
                delta = c_n - b_n
                changed = delta != 0
                if changed:
                    changed_count += 1
                diffs[path] = {"baseline_count": b_n, "current_count": c_n, "delta": delta, "changed": changed}
                sign = "+" if delta > 0 else ""
                summary_parts.append(f"{path}: {b_n} -> {c_n} items [{sign}{delta}]")
            else:
                changed = not templating._equal(b_val, c_val)
                if changed:
                    changed_count += 1
                diffs[path] = {"baseline": b_val, "current": c_val, "changed": changed}
                summary_parts.append(f"{path}: {'changed' if changed else 'unchanged'}")
        summary = ("Compared with %s: %s" % (base_run_id, "; ".join(summary_parts[:6]))) if summary_parts else ("Compared with %s: no comparable metrics." % base_run_id)
        return {
            "status": "done",
            "summary": summary[:1000],
            "data": {"has_baseline": True, "baseline_run_id": base_run_id, "diffs": diffs, "changed_count": changed_count},
        }
    raise ValueError("Unsupported Richi step type: " + kind)

def waiting_gates_queue(conn, *, limit=30):
    """Unified 'Waiting for me' queue of all active human gate/checklist steps across projects (excludes eval runs)."""
    if not scenario_registry.has_scenario_tables(conn):
        return []
    rows = conn.execute(
        "SELECT r.id, s.step_key, s.step_id, s.type, s.matrix_json, s.started_at, "
        "r.scenario_id, r.project_id, r.definition_json, r.inputs_json, r.created_by_chat, r.created_by_agent, "
        "r.run_kind, r.meta_json "
        "FROM scenario_steps s "
        "JOIN scenario_runs r ON r.id = s.run_id "
        "WHERE r.status IN ('running', 'waiting') AND s.status = 'waiting_human' "
        "AND r.run_kind <> 'eval' "
        "ORDER BY s.started_at ASC, s.run_id ASC LIMIT ?",
        (limit,),
    ).fetchall()
    if not rows:
        return []
    repo_cache = {}
    steps_cache = {}
    queue = []
    for row in rows:
        rid = row["id"]
        try:
            defn = json.loads(row["definition_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(defn, dict) or not isinstance(defn.get("steps"), list):
            continue
        spec = _step_by_id_map(defn).get(row["step_id"])
        if not spec:
            continue
        pid = row["project_id"]
        if pid and pid not in repo_cache:
            prow = conn.execute("SELECT repo_path FROM projects WHERE id = ?", (pid,)).fetchone()
            repo_cache[pid] = prow[0] if prow else None
        if rid not in steps_cache:
            steps_cache[rid] = _load_steps(conn, rid)
        ctx = _context(row, steps_cache[rid], defn, project_path=repo_cache.get(pid),
                       agent=row["created_by_agent"])
        if row["matrix_json"]:
            try:
                ctx["matrix"] = json.loads(row["matrix_json"])
            except (ValueError, TypeError):
                pass
        params = spec.get("params") or {}
        title = spec.get("title") or row["step_id"]
        try:
            title = _render_field(title, ctx, line=True, limit=scenario_format.MAX_TITLE, empty=False)
        except (templating.Unresolved, ValueError):
            pass
        item = {
            "run_id": rid,
            "scenario_id": row["scenario_id"],
            "scenario_title": defn.get("title") or row["scenario_id"],
            "project_id": pid,
            "run_kind": row["run_kind"] or "prod",
            "step_key": row["step_key"],
            "step_id": row["step_id"],
            "type": row["type"],
            "title": title,
            "created_by_chat": row["created_by_chat"],
            "started_at": row["started_at"],
        }
        if row["type"] == "gate":
            q = params.get("question") or ""
            try:
                q = _render_field(q, ctx, line=False, limit=4000, empty=False)
            except (templating.Unresolved, ValueError):
                pass
            item["question"] = q
            item["options"] = list(params.get("options") or [])
            item["allow_comment"] = params.get("allow_comment", True)
        elif row["type"] == "checklist":
            rendered_items = []
            for it in (params.get("items") or []):
                txt = it.get("text", "") if isinstance(it, dict) else str(it)
                try:
                    txt = _render_field(txt, ctx, line=True, limit=1000, empty=False)
                except (templating.Unresolved, ValueError):
                    pass
                rendered_items.append({"text": txt, "required": bool(it.get("required")) if isinstance(it, dict) else False})
            item["items"] = rendered_items
        queue.append(item)
    return queue


def _lookup_dotted(data, path):
    value = data
    for segment in path.split("."):
        if isinstance(value, dict) and segment in value:
            value = value[segment]
        else:
            return False, None
    return True, value
