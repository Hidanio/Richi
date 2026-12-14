"""Review Hub aggregation, structured finding feedback, and scoped false-positive learnings.

Feedback is stored per run in `scenario_runs.feedback_json` (bounded to 64 KiB / 250 items)
with an immutable audit event in `scenario_events`. Promoted false-positive patterns are stored as confirmed
`fact` entries ONLY via explicit human CLI invocation (`allow_remember_pattern=True`), never from the map UI
or automated `memory.record` steps.
"""
from datetime import datetime, timezone
import hashlib
import json
import re
import time

from . import git_evidence, rules, scenario_findings, scenario_format, scenario_registry, scenario_runs, scenario_steps
from .scenario_findings import _extract_run_findings, _parse_utc, parse_feedback_json
from .scenario_steps import (
    FP_MAX_INJECT,
    FP_STALE_DAYS,
    FP_TAG,
    _is_stale,
    _parse_fp_summary,
    load_scoped_fp_learnings,
)


def count_scoped_fp_health(conn, *, project_id=None, now_dt=None, include_all_projects=False):
    """Count total, fresh, and stale (>90d) confirmed FP fact entries without top-N truncation."""
    ref_dt = now_dt or datetime.now(timezone.utc)
    if project_id is not None:
        rows = conn.execute(
            "SELECT DISTINCT e.id, e.updated_at, e.tags "
            "FROM entries e LEFT JOIN entry_projects ep ON ep.entry_id = e.id "
            "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
            "AND (ep.project_id = ? OR ep.project_id IS NULL)",
            ('%"false-positive"%', project_id),
        ).fetchall()
    elif include_all_projects:
        rows = conn.execute(
            "SELECT e.id, e.updated_at, e.tags FROM entries e "
            "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ?",
            ('%"false-positive"%',),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT e.id, e.updated_at, e.tags FROM entries e "
            "WHERE e.kind = 'fact' AND e.knowledge_state = 'confirmed' AND e.tags LIKE ? "
            "AND NOT EXISTS (SELECT 1 FROM entry_projects ep WHERE ep.entry_id = e.id)",
            ('%"false-positive"%',),
        ).fetchall()
    total = 0
    stale = 0
    seen = set()
    for eid, updated_at, raw_tags in rows:
        if eid in seen:
            continue
        seen.add(eid)
        try:
            tags = json.loads(raw_tags or "[]")
        except (ValueError, TypeError):
            tags = []
        if FP_TAG not in tags:
            continue
        total += 1
        if _is_stale(updated_at, ref_dt):
            stale += 1
    return {"total": total, "fresh": total - stale, "stale": stale}


MAX_FEEDBACK_BYTES = 64 * 1024
MAX_FEEDBACK_ITEMS = 250
MAX_BATCH_ITEMS = 100
MAX_NOTE_CHARS = 1000
MAX_SCOPE_PATHS = 10

VERDICTS = ("actionable_bug", "valid_nit", "false_positive")
RESOLUTIONS = ("open", "fixed", "wont_fix", "unreviewed_dismissed")


def _review_domain_spec():
    for dv in scenario_registry.DOMAIN_VIEWS:
        if dv.get("id") == "review":
            return dv
    return {"match_tags": ["review", "bug-hunt", "pre-commit"], "empty_cta_templates": ["review", "bug-hunt"]}


REVIEW_TAGS = frozenset(str(t).lower() for t in _review_domain_spec().get("match_tags") or ("review", "bug-hunt", "pre-commit"))
_CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def get_run_feedback(conn, run_id):
    """Return latest-wins feedback map `{finding_id: {...}}` stored on `scenario_runs.feedback_json`."""
    row = conn.execute("SELECT feedback_json FROM scenario_runs WHERE id = ?", (str(run_id),)).fetchone()
    if row is None or not row[0]:
        return {}
    return parse_feedback_json(row[0])


def _clean_single_line(value, field, api, *, min_len=0, max_len=500):
    if not isinstance(value, str) or _CTRL_CHARS.search(value):
        raise scenario_runs._failure(api, f"{field} must be valid text without control characters", "invalid_input")
    collapsed = " ".join(value.split()).strip()
    if len(collapsed) < min_len or len(collapsed) > max_len:
        raise scenario_runs._failure(
            api, f"{field} must be {min_len}-{max_len} characters", "invalid_input"
        )
    return collapsed


def _clean_scope_paths(paths, api):
    if not isinstance(paths, list) or not paths:
        raise scenario_runs._failure(api, "remember_pattern requires at least one --scope-path", "invalid_input")
    if len(paths) > MAX_SCOPE_PATHS:
        raise scenario_runs._failure(api, f"At most {MAX_SCOPE_PATHS} scope paths allowed", "invalid_input")
    cleaned = []
    for raw in paths:
        if not isinstance(raw, str):
            raise scenario_runs._failure(api, "Invalid scope_path: must be text", "invalid_input")
        trimmed = raw.strip().rstrip("/")
        p, err = scenario_findings._safe_rel_repo_path(trimmed)
        if err:
            raise scenario_runs._failure(api, "Invalid scope_path: " + err, "invalid_input")
        if p not in cleaned:
            cleaned.append(p)
    return cleaned


def _fp_pattern_summary(scope_paths, condition, revision, note, previous):
    if previous and not revision and not note:
        return previous
    lines = previous.splitlines() if previous else [
        "Scope paths: " + json.dumps(scope_paths, ensure_ascii=False),
        "Safety condition: " + condition,
    ]
    rationale_at = next((i for i, line in enumerate(lines) if line.lstrip().lower().startswith("rationale:")), len(lines))
    if note:
        lines[rationale_at:rationale_at + 1] = ["Rationale: " + note]
    if revision:
        header = "Created rev: " + revision
        for i, line in enumerate(lines[:rationale_at]):
            if line.lstrip().lower().startswith("created rev:"):
                lines[i] = header
                break
        else:
            lines.insert(rationale_at, header)
    return "\n".join(lines)


def pin_feedback_revisions(conn, api, run_id, items, project_path):
    """Resolve revision names once in the run's checkout before taking the write lock."""
    if len(items) > MAX_BATCH_ITEMS:
        raise scenario_runs._failure(api, f"At most {MAX_BATCH_ITEMS} feedback items per request", "invalid_input")
    pending = {}
    prepared = list(items)
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not item.get("remember_pattern") or item.get("created_rev") is None:
            continue
        rev = _clean_single_line(item["created_rev"], "created_rev", api, max_len=120)
        if not rev or git_evidence.OID.fullmatch(rev.lower()):
            continue
        if rev.startswith("-") or ".." in rev or not re.fullmatch(r"[A-Za-z0-9._/~^-]+", rev):
            raise scenario_runs._failure(api, "Invalid created_rev: must be a valid Git revision specifier", "invalid_input")
        pending.setdefault(rev, []).append(index)
    if not pending:
        return prepared
    with api.transaction(conn, write=False):
        scenario_runs.require_scenario_schema(conn, api)
        run = scenario_runs._load_run(conn, run_id, api)
        if project_path is not None:
            project, project_path = api.match_project_checkout(conn, project_path)
            scenario_runs._check_run_project(run, project, api)
        root = scenario_steps._project_repo_root(conn, run["project_id"], project_path)
    if not root:
        raise scenario_runs._failure(api, "Resolving created_rev requires a project checkout or a full commit ID", "invalid_input")
    with git_evidence.operation_deadline(time.monotonic() + scenario_findings.MAX_IO_SECONDS):
        for rev, indexes in pending.items():
            try:
                commit = git_evidence._resolve(root, rev)
            except (git_evidence.GitEvidenceError, OSError) as exc:
                raise scenario_runs._failure(api, f"Cannot resolve created_rev {rev!r} to a commit", "invalid_input") from exc
            for index in indexes:
                prepared[index] = dict(items[index], created_rev=commit)
    return prepared


def _remember_fp_pattern(conn, api, run_row, item, author, at_iso):
    """Persist a scoped false-positive learning as a confirmed fact entry."""
    scope_paths = _clean_scope_paths(item.get("scope_paths"), api)
    cond = _clean_single_line(
        item.get("safety_condition"), "safety_condition", api, min_len=10, max_len=500
    )
    created_rev = item.get("created_rev")
    if created_rev is not None:
        created_rev = _clean_single_line(created_rev, "created_rev", api, max_len=120).lower() or None
        if created_rev and not git_evidence.OID.fullmatch(created_rev):
            raise scenario_runs._failure(api, "Invalid created_rev: expected a full commit ID", "invalid_input")
    fid = item["finding_id"]
    raw_title = item.get("title")
    if raw_title is not None:
        raw_title = _clean_single_line(raw_title, "title", api, min_len=0, max_len=180)
    title = raw_title if raw_title else f"FP pattern ({scope_paths[0]}): {cond[:90]}"
    note_raw = item.get("note")
    note = _clean_single_line(note_raw, "note", api, min_len=0, max_len=500) if note_raw else ""

    sig_payload = json.dumps(
        [run_row["project_id"], sorted(scope_paths), cond.lower()],
        ensure_ascii=False, separators=(",", ":"),
    )
    entry_id = "fact:fp-" + hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:12]

    sources = [
        {"reference": "scenario-run:" + run_row["id"], "type": "scenario-run", "label": run_row["id"]},
        {"reference": "finding:" + fid, "type": "finding", "label": fid},
    ]
    tags = [FP_TAG, "review-learning", "scenario:" + run_row["scenario_id"]]
    existing = api.entry_record(conn, entry_id)
    if existing is not None:
        current = api.entry_get(conn, entry_id, history=False)
        updated = {k: v for k, v in current.items() if k not in ("created_at", "updated_at", "history")}
        updated["title"] = raw_title or current["title"]
        updated["summary"] = _fp_pattern_summary(scope_paths, cond, created_rev, note, current["summary"])
        updated["knowledge_state"] = "confirmed"
        updated["verified_at"] = at_iso
        scenario_steps.merge_entry_evidence(updated, sources, tags)
        updated["expected_updated_at"] = current["updated_at"]
        put_res = api.entry_put(conn, updated)
    else:
        record = {
            "id": entry_id,
            "kind": "fact",
            "title": title,
            "summary": _fp_pattern_summary(scope_paths, cond, created_rev, note, ""),
            "project_ids": [run_row["project_id"]] if run_row["project_id"] else [],
            "knowledge_state": "confirmed",
            "verified_at": at_iso,
            "sources": sources,
            "tags": tags,
            "expected_updated_at": None,
        }
        put_res = api.entry_put(conn, record)
    return {"entry_id": entry_id, "status": put_res["status"], "scope_paths": scope_paths}


def record_feedback(conn, api, run_id, items, *, checked_project=None, author=None,
                    allow_remember_pattern=True, now_override=None):
    """Record one or more finding feedback items (verdict + resolution) for a scenario run."""
    scenario_runs.require_scenario_schema(conn, api)
    author = author or rules.current_author()
    at_iso = scenario_runs._format_iso(scenario_runs._now_dt(api, now_override))
    run_row = scenario_runs._load_run(conn, run_id, api)
    scenario_runs._check_run_project(run_row, checked_project, api)
    run_meta = scenario_runs.decode_run_meta(run_row)
    run_kind = run_row["run_kind"] or run_meta.get("kind", "prod")
    if run_kind == "eval" or run_meta.get("case_id") is not None:
        raise scenario_runs._failure(
            api, f"Cannot record review feedback on isolated eval run {run_id}", "invalid_state"
        )

    if not isinstance(items, list) or not items:
        raise scenario_runs._failure(api, "At least one feedback item is required", "invalid_input")
    if len(items) > MAX_BATCH_ITEMS:
        raise scenario_runs._failure(api, f"At most {MAX_BATCH_ITEMS} feedback items per request", "invalid_input")

    known_fids = None
    findings_by_id = {}
    rem_map = {}
    try:
        run_defn = json.loads(run_row["definition_json"])
        run_steps = scenario_runs._load_steps(conn, run_id)
        extracted_findings, _ = _extract_run_findings(run_defn, run_steps)
        findings_by_id = {f["finding_id"]: f for f in extracted_findings}
        known_fids = set(findings_by_id)
        rem_map = scenario_findings.remediated_files_by_step(
            run_defn, run_steps, manual_skips=scenario_runs.decode_run_meta(run_row).get("manual_skips") or ()
        )
    except (ValueError, TypeError, KeyError):
        known_fids = None
        findings_by_id = {}
        rem_map = {}

    current = parse_feedback_json(scenario_format.row_opt(run_row, "feedback_json"))
    pending_patterns = []
    recorded_patterns = []
    audit_items = []

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise scenario_runs._failure(api, f"items[{idx}] must be an object", "invalid_input")
        fid = item.get("finding_id")
        if not isinstance(fid, str) or not fid.strip() or len(fid) > 80 or any(ord(c) < 32 or ord(c) == 127 for c in fid):
            raise scenario_runs._failure(api, f"items[{idx}].finding_id must be valid nonempty text", "invalid_input")
        fid = fid.strip()
        verdict = item.get("verdict")
        resolution = item.get("resolution")
        if verdict is None and resolution is None:
            raise scenario_runs._failure(api, f"items[{idx}] must set verdict and/or resolution", "invalid_input")
        if verdict is not None and verdict not in VERDICTS:
            raise scenario_runs._failure(api, f"items[{idx}].verdict must be one of {', '.join(VERDICTS)}", "invalid_input")
        if resolution is not None and resolution not in RESOLUTIONS:
            raise scenario_runs._failure(api, f"items[{idx}].resolution must be one of {', '.join(RESOLUTIONS)}", "invalid_input")
        note = item.get("note")
        if note is not None:
            if not isinstance(note, str) or len(note) > MAX_NOTE_CHARS or "\x00" in note:
                raise scenario_runs._failure(api, f"items[{idx}].note must be text <= {MAX_NOTE_CHARS} chars", "invalid_input")
            note = note.strip()

        prev = current.get(fid) if isinstance(current.get(fid), dict) else {}
        explicit_res = resolution if resolution is not None else prev.get("resolution")
        entry = {
            "verdict": verdict if verdict is not None else prev.get("verdict"),
            "resolution": explicit_res,
            "updated_at": at_iso,
            "by": author.by,
        }
        if note is not None:
            if note:
                entry["note"] = note
        elif prev.get("note"):
            entry["note"] = prev["note"]
        if prev.get("pattern_entry_id"):
            entry["pattern_entry_id"] = prev["pattern_entry_id"]

        if item.get("remember_pattern"):
            if not allow_remember_pattern:
                raise scenario_runs._failure(
                    api, "Promoting FP patterns to memory is only allowed via CLI (richi scenario feedback --remember-pattern)",
                    "forbidden",
                )
            if run_kind != "prod":
                raise scenario_runs._failure(
                    api, f"Cannot promote confirmed FP pattern from non-prod ({run_kind}) run {run_id}",
                    "invalid_state",
                )
            if entry["verdict"] != "false_positive":
                raise scenario_runs._failure(
                    api, "remember_pattern requires verdict='false_positive'", "invalid_input"
                )
            if known_fids is None or fid not in known_fids:
                raise api.NotFoundError(
                    f"Cannot promote FP pattern for unknown finding_id '{fid}' in run {run_id}"
                )
            # Validate pattern fields before mutating entries or feedback_json.
            _clean_scope_paths(item.get("scope_paths"), api)
            _clean_single_line(item.get("safety_condition"), "safety_condition", api, min_len=10, max_len=500)
            if item.get("created_rev") is not None:
                _clean_single_line(item.get("created_rev"), "created_rev", api, min_len=0, max_len=120)
            if item.get("title") is not None:
                _clean_single_line(item.get("title"), "title", api, min_len=0, max_len=180)
            if item.get("note"):
                _clean_single_line(item.get("note"), "note", api, min_len=0, max_len=500)
            pending_patterns.append((fid, dict(item, finding_id=fid)))
            entry["pattern_entry_id"] = "fact:fp-000000000000"

        eff_res = entry["resolution"] or (
            scenario_findings.default_finding_resolution(findings_by_id[fid], rem_map)
            if fid in findings_by_id else "open"
        )
        current[fid] = entry
        audit_items.append({
            "finding_id": fid,
            "verdict": entry["verdict"],
            "resolution": eff_res,
        })

    if len(current) > MAX_FEEDBACK_ITEMS:
        raise scenario_runs._failure(api, f"Feedback store limit exceeded ({MAX_FEEDBACK_ITEMS} items per run)", "limit")
    probe_encoded = json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    if len(probe_encoded.encode("utf-8")) > MAX_FEEDBACK_BYTES:
        raise scenario_runs._failure(api, f"Feedback payload exceeds {MAX_FEEDBACK_BYTES} bytes", "limit")

    for pat_fid, pat_item in pending_patterns:
        pat = _remember_fp_pattern(conn, api, run_row, pat_item, author, at_iso)
        current[pat_fid]["pattern_entry_id"] = pat["entry_id"]
        recorded_patterns.append(pat)

    encoded = json.dumps(current, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_FEEDBACK_BYTES:
        raise scenario_runs._failure(api, f"Feedback payload exceeds {MAX_FEEDBACK_BYTES} bytes", "limit")

    # Isolated column update: never touch revision or updated_at so concurrent step CAS and run ordering stay unaffected.
    conn.execute("UPDATE scenario_runs SET feedback_json = ? WHERE id = ?", (encoded, run_id))
    scenario_runs._record_event(
        conn, at_iso, run_row["scenario_id"], run_id, None, "finding_feedback",
        author.by, author.agent, {"items": audit_items[:30], "count": len(audit_items)},
    )
    visible_feedback = {
        k: dict(
            v,
            resolution=v.get("resolution") or (
                scenario_findings.default_finding_resolution(findings_by_id[k], rem_map)
                if k in findings_by_id else "open"
            ),
        )
        if isinstance(v, dict) else v
        for k, v in current.items()
    }
    res = {
        "view": "scenario-feedback",
        "status": "recorded",
        "run_id": run_id,
        "count": len(audit_items),
        "feedback": visible_feedback,
        "recorded_patterns": recorded_patterns,
    }
    if known_fids is not None:
        unmatched = sorted({it["finding_id"] for it in audit_items if it["finding_id"] not in known_fids})
        if unmatched:
            res["unmatched_finding_ids"] = unmatched
    return res


# ---------------------------------------------------------------- Review Hub Snapshot


def _is_primary_review_definition(defn):
    if defn.get("category") == "review":
        return True
    tags = {str(t).lower() for t in (defn.get("tags") or ())}
    return bool(tags & REVIEW_TAGS)


def _is_review_definition(defn):
    if _is_primary_review_definition(defn):
        return True
    for step in defn.get("steps") or ():
        for chk in step.get("checks") or ():
            if chk.get("kind") == "findings_grounded":
                return True
        out_data = (step.get("outputs") or {}).get("data") or {}
        if "findings" in out_data:
            return True
    return False


_TUNING_INPUTS = frozenset({"focus", "strict", "angles", "passes", "trajectories", "depth", "effort", "focus_areas", "test_cmd"})


def _clean_scope_val(val):
    if val is None or isinstance(val, bool):
        return None
    txt = str(val).strip()
    return txt or None


_PRIMARY_SCOPE_KEYS = frozenset({"branch", "target", "scope_target", "feature"})


def _scope_target_key(inputs_json, defn=None):
    """Extract normalized branch/target/input scope for cross-run likely_fixed grouping (ignoring tuning/secret inputs)."""
    try:
        inp = json.loads(inputs_json or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(inp, dict):
        return None
    branch = _clean_scope_val(inp.get("branch"))
    target = (
        _clean_scope_val(inp.get("target"))
        or _clean_scope_val(inp.get("scope_target"))
        or _clean_scope_val(inp.get("feature"))
    )
    extra = ()
    has_scope_inputs = False
    if isinstance(defn, dict) and isinstance(defn.get("inputs"), dict):
        decl_inputs = defn["inputs"]
        extra_pairs = []
        for k in sorted(decl_inputs):
            if k in _TUNING_INPUTS:
                continue
            spec = decl_inputs.get(k)
            if isinstance(spec, dict) and spec.get("type") == "secret":
                continue
            has_scope_inputs = True
            if k in _PRIMARY_SCOPE_KEYS:
                continue
            cleaned = _clean_scope_val(inp.get(k))
            if cleaned is not None:
                extra_pairs.append((k, cleaned))
        extra = tuple(extra_pairs)
    if branch is None and target is None and not extra and has_scope_inputs:
        return None
    return (branch, target, extra)


def review_hub_snapshot(conn, api=None, *, project_id=None, limit=30, strict_cli=False, checked_project=None):
    """Aggregate Review Hub KPIs, deduped Findings Inbox, and FP health for the Scenarios > Review tab and CLI."""
    if strict_cli and api is not None:
        scenario_runs.require_scenario_schema(conn, api)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise scenario_runs._failure(api, "--limit must be between 1 and 200", "invalid_input")
        if project_id is not None and checked_project is not None and project_id != checked_project:
            raise scenario_runs._failure(
                api, f"Scenario review-hub --project '{project_id}' does not match --project-path project '{checked_project}'",
                "project_mismatch",
            )
        if project_id is not None:
            api.require_project(conn, project_id)
    caps = scenario_registry.detect_capabilities(conn)
    domain_spec = _review_domain_spec()
    empty_ctas = list(domain_spec.get("empty_cta_templates") or ["review", "bug-hunt"])
    projects = [{"id": r[0], "name": r[1], "repo_path": r[2] or ""} for r in conn.execute(
        "SELECT id, name, repo_path FROM projects ORDER BY name, id")]
    now_dt = datetime.now(timezone.utc)
    fp_all, _ = load_scoped_fp_learnings(
        conn, project_id=project_id, now_dt=now_dt, limit=50, include_all_projects=(project_id is None),
    )
    fp_health = count_scoped_fp_health(
        conn, project_id=project_id, now_dt=now_dt, include_all_projects=(project_id is None),
    )

    empty_kpis = {
        "signal_mix": {
            "actionable_bugs": 0, "valid_nits": 0, "false_positives": 0, "unlabeled": 0,
            "labeled_total": 0, "total_findings": 0, "label_coverage": None,
            "actionable_share": None, "actionable_bug_share": None, "sufficient_sample": False,
        },
        "open_blockers": {"p0": 0, "p1": 0, "total": 0, "likely_fixed": 0},
        "step_signal_table": [],
        "disprove_yield": {"candidates": 0, "disproved": 0, "survived": 0, "disprove_rate": None},
        "fp_health": fp_health,
    }

    if not caps["review_hub"]:
        return {
            "view": "scenario-review-hub",
            "capabilities": caps,
            "project_id": project_id,
            "projects": projects,
            "runs_analyzed": 0,
            "kpis": empty_kpis,
            "findings": [],
            "fp_patterns": fp_all,
            "empty_cta_templates": empty_ctas,
        }

    # Classify the frozen definition so later edits cannot change the run's review status.
    clauses = ["r.run_kind = 'prod'", "r.status <> 'cancelled'"]
    params = []
    if project_id is not None:
        clauses.append("r.project_id = ?")
        params.append(project_id)
    where = " WHERE " + " AND ".join(clauses)

    review_runs = []
    prefetched_steps = {}
    rows = conn.execute(
        "SELECT r.id, r.scenario_id, r.scenario_version, r.project_id, r.status, r.run_kind, r.definition_json, "
        "r.inputs_json, r.feedback_json, r.meta_json, r.created_at, r.updated_at "
        "FROM scenario_runs r" + where + " ORDER BY r.created_at DESC, r.id DESC", params,
    )
    for r in rows:
        try:
            defn = json.loads(r["definition_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(defn, dict) or not _is_review_definition(defn):
            continue
        if not _is_primary_review_definition(defn):
            cand_steps = conn.execute(
                "SELECT * FROM scenario_steps WHERE run_id = ? "
                "ORDER BY position, COALESCE(matrix_index, -1), step_key",
                (r["id"],),
            ).fetchall()
            _, cand_meta = _extract_run_findings(defn, cand_steps)
            if not cand_meta.get("has_emitting_step"):
                continue
            prefetched_steps[r["id"]] = cand_steps
        review_runs.append((r, defn))
        if len(review_runs) >= limit:
            break

    review_run_ids = [r["id"] for r, _ in review_runs if r["id"] not in prefetched_steps]
    fb_map = {r["id"]: parse_feedback_json(r["feedback_json"]) for r, _ in review_runs}
    steps_by_run = dict(prefetched_steps)
    for i in range(0, len(review_run_ids), 500):
        chunk = review_run_ids[i : i + 500]
        placeholders = ",".join("?" for _ in chunk)
        for srow in conn.execute(
            f"SELECT * FROM scenario_steps WHERE run_id IN ({placeholders}) "
            "ORDER BY run_id, position, COALESCE(matrix_index, -1), step_key",
            chunk,
        ).fetchall():
            steps_by_run.setdefault(srow["run_id"], []).append(srow)

    # Track newest done run per (scenario_id, project_id, scope_key) with its chronological index
    latest_done_findings = {}
    per_run_extracted = []
    remediated_by_run = {}
    for run_idx, (r, defn) in enumerate(review_runs):
        step_rows = steps_by_run.get(r["id"], [])
        deduped, dmeta = _extract_run_findings(defn, step_rows)
        rem_map = scenario_findings.remediated_files_by_step(
            defn, step_rows, manual_skips=scenario_runs.decode_run_meta(r).get("manual_skips") or ()
        )
        remediated_by_run[r["id"]] = rem_map
        per_run_extracted.append((run_idx, r, defn, deduped, dmeta))
        scope_key = _scope_target_key(r["inputs_json"], defn)
        group_key = (r["scenario_id"], r["project_id"], scope_key) if scope_key is not None else None
        if (group_key is not None and r["status"] == "done" and dmeta.get("has_emitting_step")
                and group_key not in latest_done_findings):
            run_fb_done = fb_map.get(r["id"]) or {}
            active_in_done = [
                f for f in deduped
                if f["status"] != "disproved"
                and ((run_fb_done.get(f["finding_id"]) or {}).get("resolution")
                     or scenario_findings.default_finding_resolution(f, rem_map)) != "fixed"
            ]
            latest_done_findings[group_key] = (
                run_idx,
                r["id"],
                {f["finding_id"] for f in active_in_done},
                active_in_done,
            )

    inbox = []
    actionable = valid_nit = false_pos = unlabeled = 0
    open_p0 = open_p1 = likely_fixed_cnt = 0
    step_signal = {}
    disp_cand = disp_rem = 0

    for run_idx, r, defn, deduped, dmeta in per_run_extracted:
        rid = r["id"]
        run_fb = fb_map.get(rid) or {}
        if dmeta["has_disprove"]:
            disp_cand += dmeta["candidates"]
            disp_rem += dmeta["disproved"]
        scope_key = _scope_target_key(r["inputs_json"], defn)
        newest_done = latest_done_findings.get((r["scenario_id"], r["project_id"], scope_key)) if scope_key is not None else None
        rem_map = remediated_by_run.get(rid) or {}

        for f in deduped:
            fb = run_fb.get(f["finding_id"]) or {}
            verdict = fb.get("verdict")
            default_res = scenario_findings.default_finding_resolution(f, rem_map)
            resolution = fb.get("resolution") or default_res
            likely_fixed = False
            # Only flag likely_fixed for runs STRICTLY OLDER than newest_done (run_idx > newest_done_idx)
            if (f["status"] != "disproved" and resolution == "open" and verdict != "false_positive"
                    and newest_done is not None and run_idx > newest_done[0]):
                still_present = (
                    f["finding_id"] in newest_done[2]
                    or any(scenario_findings.findings_similar(f, nf) for nf in newest_done[3])
                )
                if not still_present:
                    likely_fixed = True

            enriched = dict(f)
            enriched.update({
                "run_id": rid,
                "scenario_id": r["scenario_id"],
                "scenario_title": defn.get("title") or r["scenario_id"],
                "project_id": r["project_id"],
                "run_created_at": r["created_at"],
                "verdict": verdict,
                "resolution": resolution,
                "note": fb.get("note") or "",
                "pattern_entry_id": fb.get("pattern_entry_id"),
                "likely_fixed": likely_fixed,
            })
            inbox.append(enriched)

            # Metrics only count active (non-disproved) findings in signal_mix
            if f["status"] != "disproved":
                if verdict == "actionable_bug":
                    actionable += 1
                elif verdict == "valid_nit":
                    valid_nit += 1
                elif verdict == "false_positive":
                    false_pos += 1
                else:
                    unlabeled += 1

                if resolution == "open" and verdict != "false_positive":
                    if f["severity"] == "P0":
                        open_p0 += 1
                        if likely_fixed:
                            likely_fixed_cnt += 1
                    elif f["severity"] == "P1":
                        open_p1 += 1
                        if likely_fixed:
                            likely_fixed_cnt += 1

                sid = f["step_id"] or "unknown"
                scn_id = r["scenario_id"]
                sb_key = (scn_id, sid)
                sb = step_signal.setdefault(sb_key, {
                    "scenario_id": scn_id, "step_id": sid, "total": 0, "actionable": 0,
                    "valid_nit": 0, "false_positive": 0, "unlabeled": 0,
                })
                sb["total"] += 1
                if verdict == "actionable_bug":
                    sb["actionable"] += 1
                elif verdict == "valid_nit":
                    sb["valid_nit"] += 1
                elif verdict == "false_positive":
                    sb["false_positive"] += 1
                else:
                    sb["unlabeled"] += 1

    labeled = actionable + valid_nit + false_pos
    total_active = labeled + unlabeled
    step_table = []
    for sb in sorted(step_signal.values(), key=lambda x: (-x["total"], x["scenario_id"], x["step_id"])):
        lab = sb["actionable"] + sb["valid_nit"] + sb["false_positive"]
        sb["signal_rate"] = round((sb["actionable"] + sb["valid_nit"]) / lab, 4) if lab else None
        step_table.append(sb)

    disp_survived = max(0, disp_cand - disp_rem)
    kpis = {
        "signal_mix": {
            "actionable_bugs": actionable,
            "valid_nits": valid_nit,
            "false_positives": false_pos,
            "unlabeled": unlabeled,
            "labeled_total": labeled,
            "total_findings": total_active,
            "label_coverage": round(labeled / total_active, 4) if total_active else None,
            "actionable_share": round((actionable + valid_nit) / labeled, 4) if labeled else None,
            "actionable_bug_share": round(actionable / labeled, 4) if labeled else None,
            "sufficient_sample": labeled >= 15,
        },
        "open_blockers": {
            "p0": open_p0,
            "p1": open_p1,
            "total": open_p0 + open_p1,
            "likely_fixed": likely_fixed_cnt,
        },
        "step_signal_table": step_table[:20],
        "disprove_yield": {
            "candidates": disp_cand,
            "disproved": disp_rem,
            "survived": disp_survived,
            "disprove_rate": min(1.0, round(disp_rem / disp_cand, 4)) if disp_cand else None,
        },
        "fp_health": fp_health,
    }

    run_order = {r["id"]: idx for idx, (r, _) in enumerate(review_runs)}
    # Sort inbox: live open blockers first, demote likely_fixed, then severity, newest run, file/line
    inbox.sort(key=lambda x: (
        1 if x["status"] == "disproved" else 0,
        1 if (x["resolution"] != "open" or x["verdict"] == "false_positive") else 0,
        1 if x["likely_fixed"] else 0,
        scenario_findings.SEVERITY_RANK.get(x["severity"], 9),
        run_order.get(x["run_id"], 10**9),
        x["file"],
        x["line"] if x["line"] is not None else 10**9,
    ))

    return {
        "view": "scenario-review-hub",
        "capabilities": caps,
        "project_id": project_id,
        "projects": projects,
        "runs_analyzed": len(review_runs),
        "kpis": kpis,
        "findings": inbox[:200],
        "fp_patterns": fp_all,
        "empty_cta_templates": empty_ctas,
    }
