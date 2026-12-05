"""Link scenario runs to canonical backlog tasks and project run summaries into task views.

Technical `task:scenario-<run_id>` entries remain in `entries` for artifact task bindings,
graph provenance and hypothesis recall, while `tracker.list_items` excludes `scenario-run`
technical records so human/agent backlogs stay clean and show attached runs inside real tasks.
"""
import hashlib
import json
import re
import subprocess
from urllib.parse import parse_qs
import uuid

from richi_launcher.runtime import lease_fds, runtime_command
from . import rules, scenario_findings, scenario_format, scenario_registry, scenario_steps, scenarios
from .scenario_findings import _extract_run_findings, parse_feedback_json
from .scenario_steps import (
    _check_run_project,
    _failure,
    _format_iso,
    _link_memory_record_to_task,
    _load_run,
    _load_steps,
    _now_dt,
    _record_event,
    _safe_link_entries,
    get_baseline_run_id,
    require_scenario_schema,
)

MAX_LINK_TASK_BYTES = 16 * 1024
MAX_TASK_TITLE = 2000
MAX_TASK_OUTCOME = 8000
PER_TASK_RUNS_LIMIT = 10
PREVIEW_STEPS_LIMIT = 14


def is_scenario_run_tags(raw_tags):
    """Return True when an entry's tags list or JSON string marks it as a synthetic `scenario-run` card."""
    if isinstance(raw_tags, list):
        return "scenario-run" in raw_tags
    if isinstance(raw_tags, str) and "scenario-run" in raw_tags:
        try:
            parsed = json.loads(raw_tags)
        except ValueError:
            return False
        return isinstance(parsed, list) and "scenario-run" in parsed
    return False


def _task_board_lookup(conn, task_ids):
    if not task_ids:
        return {}
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 5 or conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tracker_board'"
    ).fetchone() is None:
        return {}
    marks = ",".join("?" for _ in task_ids)
    return {
        row[0]: {"board_stage": row[1], "owner": row[2]}
        for row in conn.execute(
            "SELECT task_id, stage, owner FROM tracker_board WHERE task_id IN (" + marks + ")",
            tuple(task_ids),
        )
    }


def _clean_identifier(api, value, field):
    if not isinstance(value, str) or not value.strip():
        raise _failure(api, "%s must be a non-empty identifier" % field, "invalid_input")
    try:
        return api.identifier(value.strip(), field)
    except api.MemoryError as exc:
        if getattr(exc, "code", None) is None:
            raise _failure(api, str(exc), "invalid_input") from exc
        raise


def _clean_string(api, value, field, max_len):
    if not isinstance(value, str) or not value.strip():
        raise _failure(api, "%s must be a non-empty string" % field, "invalid_input")
    try:
        cleaned = api.string(value, field).strip()
    except api.MemoryError as exc:
        if getattr(exc, "code", None) is None:
            raise _failure(api, str(exc), "invalid_input") from exc
        raise
    if len(cleaned) > max_len:
        raise _failure(api, "%s must be at most %d characters" % (field, max_len), "invalid_input")
    return cleaned


def _task_summary_dict(conn, task_id):
    row = conn.execute(
        "SELECT id, kind, title, substr(summary, 1, 300) AS summary, work_state, knowledge_state, tags, updated_at "
        "FROM entries WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None or row["kind"] != "task" or is_scenario_run_tags(row["tags"]):
        return None
    proj_rows = [
        r[0]
        for r in conn.execute(
            "SELECT project_id FROM entry_projects WHERE entry_id = ? ORDER BY project_id",
            (task_id,),
        )
    ]
    board = _task_board_lookup(conn, [task_id]).get(task_id, {})
    t_state, t_proj = None, None
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tracker_items'"
    ).fetchone() is not None:
        trow = conn.execute(
            "SELECT state, project_id FROM tracker_items WHERE role = 'task' AND entry_id = ? ORDER BY project_id LIMIT 1",
            (task_id,),
        ).fetchone()
        if trow is not None:
            t_state, t_proj = trow[0], trow[1]
    return {
        "id": row["id"],
        "title": row["title"],
        "summary": row["summary"],
        "work_state": row["work_state"],
        "board_stage": board.get("board_stage"),
        "owner": board.get("owner"),
        "tracker_state": t_state,
        "knowledge_state": row["knowledge_state"],
        "project_ids": proj_rows,
        "project": t_proj or (proj_rows[0] if proj_rows else None),
        "updated_at": row["updated_at"],
    }


def validate_target_task(conn, api, task_id, *, project_id=None, strict_workspace_run=False, flag_name="--task"):
    """Validate that `task_id` is an existing real `task` entry compatible with `project_id`."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise _failure(api, "%s requires a non-empty task entry ID" % flag_name, "invalid_input")
    clean_id = _clean_identifier(api, task_id, "task_id")
    rec = api.entry_record(conn, clean_id)
    if rec is None:
        raise api.NotFoundError("Unknown task entry for %s: %s" % (flag_name, clean_id))
    if rec.get("kind") != "task":
        raise _failure(
            api,
            "Entry %s has kind %r; %s requires an entry of kind 'task'" % (clean_id, rec.get("kind"), flag_name),
            "invalid_input",
        )
    if is_scenario_run_tags(rec.get("tags")):
        raise _failure(
            api,
            "Cannot link a scenario run to synthetic scenario-run entry %s; choose a backlog task" % clean_id,
            "invalid_input",
        )
    task_projs = [
        r[0]
        for r in conn.execute(
            "SELECT project_id FROM entry_projects WHERE entry_id = ? ORDER BY project_id",
            (clean_id,),
        )
    ]
    if project_id is not None:
        if task_projs and project_id not in task_projs:
            raise _failure(
                api,
                "Task %s belongs to project(s) %s, not %s" % (clean_id, ", ".join(task_projs), project_id),
                "project_mismatch",
            )
    elif strict_workspace_run and task_projs:
        raise _failure(
            api,
            "Workspace-wide scenario run cannot link project-scoped %s %s (%s)"
            % (flag_name, clean_id, ", ".join(task_projs)),
            "project_mismatch",
        )
    return _task_summary_dict(conn, clean_id)


def _create_or_replay_backlog_task(conn, api, project_id, title, outcome=None, *, request_id=None, run_id=None):
    """Create a canonical backlog task or replay a matching `request_id`; returns `(entry_id, was_created)`."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    has_tracker = (
        version >= 4
        and not api.graph.is_artifact_draft(conn)
        and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tracker_items'"
        ).fetchone()
        is not None
    )
    if not has_tracker:
        raise _failure(
            api,
            "Creating a backlog task requires schema 4+; run 'richi migrate' first",
            "migration_required",
        )
    project = _clean_identifier(api, project_id, "project")
    api.require_project(conn, project)
    clean_title = _clean_string(api, title, "title", MAX_TASK_TITLE)
    if outcome is not None and not isinstance(outcome, str):
        raise _failure(api, "outcome must be text", "invalid_input")
    raw_outcome = outcome.strip() if isinstance(outcome, str) and outcome.strip() else clean_title
    clean_outcome = _clean_string(api, raw_outcome, "outcome", MAX_TASK_OUTCOME)

    req_id = _clean_identifier(api, request_id, "request_id") if request_id is not None else ("scn-add-" + uuid.uuid4().hex)
    values = {"project": project, "request_id": req_id, "text": clean_title, "outcome": clean_outcome}
    if run_id is not None:
        values["run_id"] = run_id
    digest = hashlib.sha256(api.dumps(["add", values]).encode("utf-8")).hexdigest()
    saved = conn.execute(
        "SELECT payload_hash, result_json FROM tracker_receipts WHERE request_id = ?",
        (req_id,),
    ).fetchone()
    if saved is not None:
        if saved["payload_hash"] != digest:
            raise _failure(api, "Tracker request_id already used for different arguments: " + req_id, "conflict")
        prev = json.loads(saved["result_json"])
        prev_tid = prev["task_id"]
        if _task_summary_dict(conn, prev_tid) is None:
            raise api.NotFoundError("Task from prior request_id no longer exists: " + prev_tid)
        return prev_tid, False

    entry_id = "task:" + uuid.uuid4().hex
    api.entry_put(
        conn,
        {
            "id": entry_id,
            "kind": "task",
            "title": clean_title,
            "summary": clean_outcome,
            "project_ids": [project],
            "knowledge_state": "hypothesis",
            "expected_updated_at": None,
            "sources": [],
        },
    )
    conn.execute(
        "INSERT INTO tracker_items(project_id, entry_id, role, state, source_ref) VALUES (?, ?, 'task', 'backlog', NULL)",
        (project, entry_id),
    )
    recorded_at = api.now()
    receipt = {
        "id": entry_id,
        "task_id": entry_id,
        "status": "added",
        "action": "add",
        "project": project,
        "recorded_at": recorded_at,
    }
    conn.execute(
        "INSERT INTO tracker_receipts(request_id, project_id, todo_id, task_id, recorded_at, changed, payload_hash, result_json) "
        "VALUES (?, ?, NULL, ?, ?, 1, ?, ?)",
        (req_id, project, entry_id, recorded_at, digest, api.dumps(receipt)),
    )
    return entry_id, True


def create_backlog_task(conn, api, project_id, title, outcome=None, *, request_id=None):
    """Create a canonical backlog task in `entries` + `tracker_items` + `tracker_receipts`."""
    entry_id, _ = _create_or_replay_backlog_task(conn, api, project_id, title, outcome, request_id=request_id)
    return entry_id


def _supersede_edge_if_exists(conn, api, raw_edge_id):
    safe_id = re.sub(r"[^A-Za-z0-9_.:-]", "-", raw_edge_id)[:190]
    row = conn.execute("SELECT id FROM graph_edges WHERE id = ?", (safe_id,)).fetchone()
    if row is None:
        return
    old = api.graph.get(conn, "edge", safe_id, api, history=False)
    if not old or old.get("knowledge_state") == "superseded":
        return
    if api.graph.node_state(conn, old["from_ref"]) is None or api.graph.node_state(conn, old["to_ref"]) is None:
        return
    api.graph.put(
        conn,
        {
            "id": safe_id,
            "from_ref": old["from_ref"],
            "to_ref": old["to_ref"],
            "kind": old["kind"],
            "description": old.get("description", ""),
            "sources": old.get("sources", []),
            "knowledge_state": "superseded",
            "verified_at": None,
            "expected_updated_at": old["updated_at"],
        },
        "edge",
        api,
    )


def _sync_completed_record_edges(conn, api, run_row, previous_task_id, new_task_id):
    """Supersede old `scn-utask-*` edges and backfill `produces` edges for completed `memory.record` steps."""
    try:
        definition = json.loads(run_row["definition_json"] or "{}")
    except ValueError:
        definition = {}
    steps_by_id = {
        step["id"]: step
        for step in (definition.get("steps") or ())
        if isinstance(step, dict) and isinstance(step.get("id"), str)
    }
    step_rows = _load_steps(conn, run_row["id"])
    if previous_task_id and previous_task_id != new_task_id:
        for srow in step_rows:
            if srow["type"] == "memory.record":
                _supersede_edge_if_exists(conn, api, "scn-utask-%s-%s" % (run_row["id"], srow["step_id"]))
    if not new_task_id:
        return
    is_prod = (run_row.get("run_kind") or "prod") == "prod"
    own_prefix = ":scenario-%s-" % run_row["id"]
    updated_run = dict(run_row, user_task_id=new_task_id)
    for srow in step_rows:
        if srow["type"] != "memory.record" or srow["status"] != "done" or not srow["result_json"]:
            continue
        spec = steps_by_id.get(srow["step_id"]) or {}
        if (spec.get("params") or {}).get("link_task", True) is False:
            continue
        try:
            res = json.loads(srow["result_json"])
        except ValueError:
            continue
        entry_id = (res.get("data") or {}).get("entry_id") if isinstance(res, dict) else None
        if not isinstance(entry_id, str) or not entry_id:
            continue
        if not is_prod and own_prefix not in entry_id:
            continue
        _link_memory_record_to_task(conn, api, updated_run, srow["step_id"], entry_id)


def link_run_task(
    conn,
    api,
    run_id,
    *,
    task_id=None,
    new_task_title=None,
    new_task_outcome=None,
    clear=False,
    project_id=None,
    checked_project=None,
    request_id=None,
    author=None,
    now_override=None,
):
    """Attach a `prod` or `fork` scenario run to an existing or newly created backlog task, or unlink it."""
    require_scenario_schema(conn, api)
    if not isinstance(run_id, str) or not run_id.strip():
        raise _failure(api, "run_id is required", "invalid_input")
    clean_run_id = run_id.strip()
    run_row = _load_run(conn, clean_run_id, api)
    _check_run_project(run_row, checked_project, api)
    if project_id is not None:
        project_id = _clean_identifier(api, project_id, "project")
        api.require_project(conn, project_id)
        if checked_project is not None and project_id != checked_project:
            raise _failure(
                api,
                "Project %s does not match --project-path project %s" % (project_id, checked_project),
                "project_mismatch",
            )
        if run_row["project_id"] is not None and project_id != run_row["project_id"]:
            raise _failure(
                api,
                "Run %s belongs to project %s, not %s" % (clean_run_id, run_row["project_id"], project_id),
                "project_mismatch",
            )
    if (run_row["run_kind"] or "prod") == "eval":
        raise _failure(api, "Isolated eval runs cannot be linked to backlog tasks", "invalid_state")

    modes = int(task_id is not None) + int(new_task_title is not None) + int(bool(clear))
    if modes != 1:
        raise _failure(
            api,
            "Specify exactly one of --task TASK_ID, --new-task TITLE, or --clear",
            "usage_error",
        )
    if new_task_outcome is not None and new_task_title is None:
        raise _failure(api, "--outcome requires --new-task TITLE", "usage_error")

    author = author or rules.current_author()
    at_iso = _format_iso(_now_dt(api, now_override))
    previous_task_id = run_row["user_task_id"]

    if clear:
        if previous_task_id is None:
            return {
                "view": "scenario-link-task",
                "status": "unchanged",
                "run_id": clean_run_id,
                "previous_task_id": None,
                "user_task_id": None,
                "task": None,
            }
        conn.execute(
            "UPDATE scenario_runs SET user_task_id = NULL, updated_at = ? WHERE id = ?",
            (at_iso, clean_run_id),
        )
        if run_row["task_entry_id"]:
            _supersede_edge_if_exists(conn, api, "scn-task-" + clean_run_id)
        _sync_completed_record_edges(conn, api, run_row, previous_task_id, None)
        _record_event(
            conn,
            at_iso,
            run_row["scenario_id"],
            clean_run_id,
            None,
            "task_unlinked",
            author.by,
            author.agent,
            {"previous_task_id": previous_task_id},
        )
        return {
            "view": "scenario-link-task",
            "status": "unlinked",
            "run_id": clean_run_id,
            "previous_task_id": previous_task_id,
            "user_task_id": None,
            "task": None,
        }

    created_new = False
    if new_task_title is not None:
        target_project = project_id or run_row["project_id"] or checked_project
        if not target_project:
            raise _failure(
                api,
                "Creating a new backlog task for a workspace-wide run requires --project ID",
                "invalid_input",
            )
        resolved_task_id, created_new = _create_or_replay_backlog_task(
            conn,
            api,
            target_project,
            new_task_title,
            new_task_outcome,
            request_id=request_id,
            run_id=clean_run_id,
        )
        task_info = _task_summary_dict(conn, resolved_task_id)
    else:
        effective_project = run_row["project_id"] or project_id
        task_info = validate_target_task(
            conn,
            api,
            task_id,
            project_id=effective_project,
            strict_workspace_run=False,
            flag_name="--task",
        )
        resolved_task_id = task_info["id"]

    if not created_new and previous_task_id == resolved_task_id:
        return {
            "view": "scenario-link-task",
            "status": "unchanged",
            "run_id": clean_run_id,
            "previous_task_id": previous_task_id,
            "user_task_id": resolved_task_id,
            "task": task_info,
        }

    conn.execute(
        "UPDATE scenario_runs SET user_task_id = ?, updated_at = ? WHERE id = ?",
        (resolved_task_id, at_iso, clean_run_id),
    )
    if run_row["task_entry_id"]:
        _safe_link_entries(
            conn,
            api,
            "scn-task-" + clean_run_id,
            run_row["task_entry_id"],
            resolved_task_id,
            "related_to",
            "Scenario run %s executed for %s" % (clean_run_id, resolved_task_id),
            [{"reference": "scenario-run:" + clean_run_id, "type": "scenario-run", "label": clean_run_id}],
            knowledge_state="hypothesis",
        )
    _sync_completed_record_edges(conn, api, run_row, previous_task_id, resolved_task_id)
    _record_event(
        conn,
        at_iso,
        run_row["scenario_id"],
        clean_run_id,
        None,
        "task_linked",
        author.by,
        author.agent,
        {
            "task_id": resolved_task_id,
            "previous_task_id": previous_task_id,
            "created_task": created_new,
        },
    )
    return {
        "view": "scenario-link-task",
        "status": "created_and_linked" if created_new else "linked",
        "run_id": clean_run_id,
        "previous_task_id": previous_task_id,
        "user_task_id": resolved_task_id,
        "task": task_info,
    }


def list_linkable_tasks(conn, *, project_id=None, limit=120):
    """List real non-`scenario-run` tasks for scenario grouping and 1-click run linking."""
    clauses = [
        "e.kind = 'task'",
        "e.knowledge_state <> 'superseded'",
        "NOT (CASE WHEN json_valid(e.tags) THEN EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value = 'scenario-run') ELSE 0 END)",
    ]
    params = []
    if project_id is not None:
        clauses.append("EXISTS (SELECT 1 FROM entry_projects epf WHERE epf.entry_id = e.id AND epf.project_id = ?)")
        params.append(project_id)
    rows = conn.execute(
        "SELECT e.id, e.title, substr(e.summary, 1, 300) AS summary, e.work_state, e.knowledge_state, e.updated_at "
        "FROM entries e WHERE " + " AND ".join(clauses) + " ORDER BY e.updated_at DESC, e.id ASC LIMIT ?",
        (*params, int(limit)),
    ).fetchall()
    if not rows:
        return []
    task_ids = [r["id"] for r in rows]
    marks = ",".join("?" for _ in task_ids)
    projs_by_task = {tid: [] for tid in task_ids}
    for tid, pid in conn.execute(
        "SELECT entry_id, project_id FROM entry_projects WHERE entry_id IN (" + marks + ") ORDER BY project_id",
        task_ids,
    ):
        projs_by_task[tid].append(pid)
    board_by_task = _task_board_lookup(conn, task_ids)
    tracker_state = {}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tracker_items'"
    ).fetchone() is not None:
        for tid, st, pid in conn.execute(
            "SELECT entry_id, state, project_id FROM tracker_items WHERE role = 'task' AND entry_id IN ("
            + marks
            + ") ORDER BY project_id",
            task_ids,
        ):
            tracker_state.setdefault(tid, (st, pid))
    out = []
    for row in rows:
        tid = row["id"]
        projs = projs_by_task.get(tid, [])
        t_state, t_proj = tracker_state.get(tid, (None, None))
        b_info = board_by_task.get(tid, {})
        out.append(
            {
                "id": tid,
                "title": row["title"],
                "summary": row["summary"],
                "work_state": row["work_state"],
                "board_stage": b_info.get("board_stage"),
                "owner": b_info.get("owner"),
                "tracker_state": t_state,
                "knowledge_state": row["knowledge_state"],
                "project_ids": projs,
                "project": t_proj or (projs[0] if projs else None),
                "updated_at": row["updated_at"],
            }
        )
    return out


def _summarize_run_findings(defn, run_row, step_rows):
    try:
        deduped, _ = _extract_run_findings(defn, step_rows)
    except (ValueError, TypeError, KeyError):
        return {"total": 0, "open": 0, "high": 0}
    findings = [f for f in deduped if isinstance(f, dict) and f.get("status") != "disproved"]
    if not findings:
        return {"total": 0, "open": 0, "high": 0}
    fb_map = parse_feedback_json(run_row.get("feedback_json"))
    open_count = 0
    high_open = 0
    for item in findings:
        raw_fb = fb_map.get(item["finding_id"])
        fb = raw_fb if isinstance(raw_fb, dict) else {}
        verdict = fb.get("verdict")
        resolution = fb.get("resolution", "open")
        if verdict == "false_positive" or resolution in ("fixed", "wont_fix", "unreviewed_dismissed"):
            continue
        open_count += 1
        if item.get("severity") in ("P0", "P1", "critical", "high"):
            high_open += 1
    return {"total": len(findings), "open": open_count, "high": high_open}


def runs_for_tasks(conn, task_ids, *, project_id=None, per_task_limit=PER_TASK_RUNS_LIMIT):
    """Batch-load compact scenario run summaries grouped by `user_task_id` (excludes `eval` runs)."""
    clean_ids = sorted({tid for tid in task_ids if isinstance(tid, str) and tid})
    if not clean_ids or not scenario_registry.has_scenario_tables(conn):
        return {}
    marks = ",".join("?" for _ in clean_ids)
    clauses = ["r.user_task_id IN (" + marks + ")", "r.run_kind <> 'eval'"]
    params = list(clean_ids)
    if project_id is not None:
        clauses.append("(r.project_id = ? OR r.project_id IS NULL)")
        params.append(project_id)
    raw_runs = conn.execute(
        "SELECT r.id, r.scenario_id, r.scope, r.project_id, r.scenario_version, r.run_kind, "
        "r.status, r.user_task_id, r.task_entry_id, r.definition_json, r.feedback_json, "
        "r.created_by_agent, r.created_at, r.updated_at "
        "FROM scenario_runs r WHERE " + " AND ".join(clauses) + " ORDER BY r.updated_at DESC, r.id DESC",
        params,
    ).fetchall()
    if not raw_runs:
        return {}

    grouped_raw = {}
    totals_by_task = {}
    kept_runs = []
    for row in raw_runs:
        utid = row["user_task_id"]
        totals_by_task[utid] = totals_by_task.get(utid, 0) + 1
        bucket = grouped_raw.setdefault(utid, [])
        if len(bucket) < per_task_limit:
            rd = dict(row)
            bucket.append(rd)
            kept_runs.append(rd)

    run_ids = [r["id"] for r in kept_runs]
    steps_by_run = {rid: [] for rid in run_ids}
    for i in range(0, len(run_ids), 500):
        chunk = run_ids[i : i + 500]
        rmarks = ",".join("?" for _ in chunk)
        for srow in conn.execute(
            "SELECT run_id, step_key, step_id, position, matrix_index, matrix_json, type, executor_role, status, result_json, reason "
            "FROM scenario_steps WHERE run_id IN (" + rmarks + ") "
            "ORDER BY position ASC, COALESCE(matrix_index, -1) ASC, step_key ASC",
            chunk,
        ):
            steps_by_run[srow["run_id"]].append(dict(srow))

    baselines = {
        bid
        for sid, pid in {(r["scenario_id"], r["project_id"]) for r in kept_runs}
        for bid in (get_baseline_run_id(conn, sid, pid),)
        if bid
    }

    result = {}
    for utid, rlist in grouped_raw.items():
        formatted = []
        for r in rlist:
            rid = r["id"]
            try:
                defn = json.loads(r["definition_json"] or "{}")
            except ValueError:
                defn = {}
            spec_by_id = {
                s["id"]: s
                for s in (defn.get("steps") or ())
                if isinstance(s, dict) and isinstance(s.get("id"), str)
            }
            srows = steps_by_run.get(rid, [])
            counts = {"total": len(srows)}
            waiting_gates = []
            steps_preview = []
            for s in srows:
                st = s["status"]
                counts[st] = counts.get(st, 0) + 1
                spec = spec_by_id.get(s["step_id"]) or {}
                raw_title = str(spec.get("title") or s["step_id"])
                safe_title = raw_title if "{{" not in raw_title else s["step_id"]
                if st == "waiting_human" and len(waiting_gates) < 3:
                    q_raw = str((spec.get("params") or {}).get("question") or "").strip()
                    waiting_gates.append(
                        {
                            "step_key": s["step_key"],
                            "title": safe_title[:160],
                            "type": s["type"],
                            "question": (q_raw[:240] if "{{" not in q_raw else ""),
                        }
                    )
                if len(steps_preview) < PREVIEW_STEPS_LIMIT:
                    p_item = {
                        "step_key": s["step_key"],
                        "step_id": s["step_id"],
                        "title": safe_title[:140],
                        "type": s["type"],
                        "executor_role": s["executor_role"],
                        "status": st,
                    }
                    if spec.get("_block_parent"):
                        p_item["block_parent"] = spec["_block_parent"]
                    steps_preview.append(p_item)
            blocked_only = (
                r["status"] == "waiting"
                and counts.get("blocked", 0) > 0
                and counts.get("waiting_human", 0) == 0
            )
            formatted.append(
                {
                    "run_id": rid,
                    "scenario_id": r["scenario_id"],
                    "scenario_title": str(defn.get("title") or r["scenario_id"])[:200],
                    "scenario_version": r["scenario_version"],
                    "scope": r["scope"],
                    "project_id": r["project_id"],
                    "run_kind": r["run_kind"] or "prod",
                    "status": r["status"],
                    "display_status": "blocked" if blocked_only else r["status"],
                    "is_baseline": rid in baselines,
                    "created_by_agent": r["created_by_agent"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "step_counts": counts,
                    "waiting_gates": waiting_gates,
                    "steps_preview": steps_preview,
                    "steps_truncated": len(srows) > len(steps_preview),
                    "findings": _summarize_run_findings(defn, r, srows),
                }
            )
        result[utid] = {"total": totals_by_task.get(utid, len(formatted)), "runs": formatted}
    return result


def runs_for_task(conn, task_id, *, project_id=None, limit=PER_TASK_RUNS_LIMIT):
    """Return `{"total": N, "runs": [...]}` for a single task entry."""
    bundle = runs_for_tasks(conn, [task_id], project_id=project_id, per_task_limit=limit)
    return bundle.get(task_id, {"total": 0, "runs": []})


def sibling_runs_light(conn, task_id, *, current_run_id=None, limit=50):
    """Lightweight sibling-run header list for `<dialog id="run-dialog">` stepper without decoding step/finding blobs."""
    if not task_id or not scenario_registry.has_scenario_tables(conn):
        return []
    rows = conn.execute(
        "SELECT id, scenario_id, project_id, scenario_version, status, updated_at, "
        "CASE WHEN json_valid(definition_json) THEN json_extract(definition_json, '$.title') ELSE NULL END AS scn_title "
        "FROM scenario_runs WHERE user_task_id = ? AND COALESCE(run_kind, 'prod') <> 'eval' "
        "ORDER BY updated_at DESC, id DESC LIMIT ?",
        (str(task_id), max(1, int(limit))),
    ).fetchall()
    raw_list = [dict(r) for r in rows]
    if current_run_id and all(r["id"] != current_run_id for r in raw_list):
        cur = conn.execute(
            "SELECT id, scenario_id, project_id, scenario_version, status, updated_at, "
            "CASE WHEN json_valid(definition_json) THEN json_extract(definition_json, '$.title') ELSE NULL END AS scn_title "
            "FROM scenario_runs WHERE id = ? AND user_task_id = ? AND COALESCE(run_kind, 'prod') <> 'eval'",
            (str(current_run_id), str(task_id)),
        ).fetchone()
        if cur is not None:
            raw_list.append(dict(cur))
    if not raw_list:
        return []
    rids = [r["id"] for r in raw_list]
    rmarks = ",".join("?" for _ in rids)
    step_flags = {
        row[0]: (int(row[1] or 0), int(row[2] or 0))
        for row in conn.execute(
            "SELECT run_id, "
            "SUM(CASE WHEN status = 'blocked' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status = 'waiting_human' THEN 1 ELSE 0 END) "
            "FROM scenario_steps WHERE run_id IN (" + rmarks + ") GROUP BY run_id",
            rids,
        )
    }
    baselines = {
        bid
        for sid, pid in {(r["scenario_id"], r["project_id"]) for r in raw_list}
        for bid in (get_baseline_run_id(conn, sid, pid),)
        if bid
    }
    out = []
    for r in raw_list:
        rid = r["id"]
        blk, wh = step_flags.get(rid, (0, 0))
        blocked_only = r["status"] == "waiting" and blk > 0 and wh == 0
        out.append({
            "run_id": rid,
            "scenario_id": r["scenario_id"],
            "scenario_title": str(r["scn_title"] or r["scenario_id"])[:200],
            "scenario_version": r["scenario_version"],
            "status": r["status"],
            "display_status": "blocked" if blocked_only else r["status"],
            "is_baseline": rid in baselines,
            "updated_at": r["updated_at"],
        })
    return out


def annotate_tracker_tasks(conn, items, project=None):
    """Attach `scenario_runs` and `scenario_runs_total` to task items on bounded web tracker pages."""
    if not items or not scenario_registry.has_scenario_tables(conn):
        return
    task_ids = [item["id"] for item in items if item.get("role") == "task" and isinstance(item.get("id"), str)]
    if not task_ids:
        return
    by_task = runs_for_tasks(conn, task_ids, project_id=project)
    for item in items:
        if item.get("role") != "task":
            continue
        info = by_task.get(item["id"])
        if info:
            item["scenario_runs"] = info["runs"]
            item["scenario_runs_total"] = info["total"]
        else:
            item["scenario_runs"] = []
            item["scenario_runs_total"] = 0


def map_scenarios_change(body, rules_source="richi map"):
    """The change object `scenario apply` receives from the map UI (sanitized provenance on add/update, UTF-8 JSON)."""
    if isinstance(body, dict):
        client_source = body.get("source")
        body = {key: value for key, value in body.items() if key != "source"}
        if body.get("action") in ("add", "update"):
            body["source"] = rules_source + ":import" if client_source == "map-import" else rules_source
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def parse_scenario_run_query(query):
    """Validate `/api/scenarios/run?id=...` query string; return `(err_tuple, None)` or `(None, run_id)`."""
    try:
        if len(query) > 256:
            return (414, {"error": "Query exceeds the size limit"}), None
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=1) if query else {}
    except ValueError:
        return (400, {"error": "Invalid query"}), None
    run_id = params.get("id", [None])[0]
    if (set(params) != {"id"} or len(params["id"]) != 1 or not run_id
            or len(run_id) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in run_id)):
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
        and body.get("action") in ("link_task", "clear_log", "set_log_ttl")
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
                              *, run_id=None, project_id=None, stdin=None, environment=None, config_args=(),
                              read_worker_output=None, limit_exc_type=ValueError, change_error_status=None,
                              list_limit=8 * 1024 * 1024, worker_limit=1024 * 1024, timeout=20):
    """Run a scenario list/run-detail/review/feedback/link_task/apply worker subprocess for the map."""
    if mode == "list":
        arguments, action, maximum = ["_scenarios_list", str(database), workspace or ""], "serve", list_limit
    elif mode == "run":
        arguments, action, maximum = ["_scenario_run", str(database), run_id], "serve", list_limit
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
        if payload.get("code") == "busy":
            return 503, {"error": "The store is busy", "code": "busy"}
        if payload.get("code") == "unavailable" or mode == "list":
            return 503, {"error": "Scenarios could not be read; run richi check", "code": "unavailable"}
        if "error" not in payload:
            return 503, {"error": "The scenarios command failed; run richi check", "code": "unavailable"}
        return (change_error_status or {}).get(payload.get("code"), 400), payload
    return 200, payload
