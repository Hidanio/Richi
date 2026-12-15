"""Scenario runs: scheduler, leases, report validation, run task entries and unified journal.

Richi never executes shell commands or spawns agents itself. Instead it owns
the deterministic state machine for every run in schema 8 tables
(`scenario_runs`, `scenario_steps`, `scenario_events`):

* `start_run` freezes a snapshot of the scenario definition, stores redacted
  inputs (secret values are never persisted), creates the run's `task` entry
  in the "scenario-run" category, and advances ready Richi-executed steps.
* `next_step` and `claim_step` return rendered step payloads for the calling
  agent (resolving skills with missing-skill warnings, rendering templates
  with field line/length profiles, checking `cwd` containment and reporting
  substituted command values) and acquire 30-minute leases.
* `report_step` validates the agent's report against `outputs` and `checks`
  (including symlink-safe `file_exists` and hardened `evidence_git`); a
  rejected report records reasons, renews the claiming chat's lease, and
  leaves the step claimed.
* `answer_step` records the human's answer to a `gate` or `checklist` step
  from the chat (enforcing gate `options`, `allow_comment` and required
  checklist items).
* `skip_step`, `retry_step`, `pause_run`, `resume_run`, `cancel_run`,
  `release_step`, `run_status`, and `list_runs` manage the lifecycle with
  optional `expected_revision` optimistic concurrency.
"""
from datetime import timedelta
import json
from pathlib import Path
import re
import shlex
import time

from . import agents, git_evidence, rules, scenario_compose, scenario_findings, scenario_format, scenario_registry, scenario_tasks, scenarios, templating
from .scenario_metrics import begin_frozen_step_work, scenario_stats
from . import scenario_artifacts
from .scenario_artifacts import MAX_ARTIFACTS, normalize_report_artifacts
from .scenario_steps import (
    ACTIVE_RUN_STATUSES,
    LEASE_SECONDS,
    MAX_EVIDENCE_ITEMS,
    MAX_GIT_EVIDENCE,
    MAX_REASON,
    MAX_REPORT_BYTES,
    TERMINAL_RUN_STATUSES,
    _GIT_REV,
    _PATH_TOKEN_RE,
    _UNSET,
    _adopt_unowned_run_if_needed,
    _all_baseline_ids,
    _as_of_where_clause,
    _baseline_key,
    _build_steps_context,
    _check_expected_revision,
    _check_run_project,
    _context,
    _decode_baseline_fingerprints,
    _delete_owned_legacy_baselines,
    _dependency_satisfied,
    _has_interactive_completed_steps,
    _encode_baseline_fingerprints,
    _expire_leases,
    _extract_path_hints,
    _failure,
    _format_iso,
    _legacy_baseline_key,
    _link_memory_record_to_task,
    _load_run,
    _load_steps,
    _lookup_dotted,
    _no_nul,
    _now_dt,
    _parse_checklist_answer,
    _parse_iso,
    _past_runs_summary,
    _r4_baseline_key,
    _record_event,
    _release_all_claims,
    build_storage_step_context,
    _render_field,
    _revert_unowned_run_if_unclaimed,
    _run_richi_step,
    _safe_link_entries,
    _sanitize_untrusted,
    _step_by_id_map,
    _step_data_for_compare,
    _substituted_values,
    _validate_runtime_secrets,
    decode_run_meta,
    failed_retry_counts,
    get_baseline_run_id,
    get_run_meta,
    instruction_text,
    known_instruction,
    measurement_reference,
    measurement_steps,
    render_instruction,
    legacy_eval_worktree_steps,
    require_scenario_schema,
    require_v4,
    set_baseline,
    set_run_meta,
    split_run_meta,
    waiting_gates_queue,
)


def _compute_run_status(run_row, step_rows, by_def):
    if run_row["status"] in ("paused", "cancelled"):
        return run_row["status"]
    for row in step_rows:
        if row["status"] == "failed" and not by_def[row["step_id"]].get("continue_on_failure"):
            return "failed"
    terminal = {"done", "skipped"}
    if all(row["status"] in terminal or (row["status"] == "failed" and by_def[row["step_id"]].get("continue_on_failure"))
           for row in step_rows):
        return "done"
    if any(row["status"] in ("ready", "claimed") for row in step_rows):
        return "running"
    return "waiting"


def _advance(conn, api, database, run_id, *, project_path=None, agent=None, now_override=None,
             force_bump=False, previous_status=None, runtime_io=None):
    """Advance the run and signal task milestones, excluding lease-only changes."""
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)
    run_row = _load_run(conn, run_id, api)
    if run_row["status"] in ("paused", "cancelled", "done", "failed"):
        if force_bump:
            conn.execute(
                "UPDATE scenario_runs SET updated_at = ?, revision = revision + 1 WHERE id = ?",
                (at_iso, run_id),
            )
            run_row = _load_run(conn, run_id, api)
        return run_row, _load_steps(conn, run_id), force_bump

    definition = json.loads(run_row["definition_json"])
    by_def = _step_by_id_map(definition)
    block_entries = decode_run_meta(run_row).get("block_entries", {})
    original_entries = len(block_entries)
    prev = previous_status if previous_status is not None else run_row["status"]
    changed = force_bump

    step_rows = _load_steps(conn, run_id)
    expired = _expire_leases(conn, run_row, step_rows, at_dt, at_iso)

    for _ in range(scenario_format.MAX_STEPS + 5):
        progressed = False
        step_rows = _load_steps(conn, run_id)
        ctx = _context(run_row, step_rows, definition, project_path=project_path, agent=agent, now_dt=at_dt,
                       block_entries=block_entries)

        for row in step_rows:
            if row["status"] != "pending":
                continue
            spec = by_def[row["step_id"]]
            if not all(_dependency_satisfied(dep, step_rows, by_def) for dep in spec["needs"]):
                continue

            try:
                enabled = scenario_compose.step_enabled(spec, by_def, step_rows, ctx, block_entries)
            except ValueError as exc:
                conn.execute(
                    "UPDATE scenario_steps SET status = 'blocked', reason = ? WHERE run_id = ? AND step_key = ?",
                    (str(exc), run_id, row["step_key"]),
                )
                _record_event(conn, at_iso, run_row["scenario_id"], run_id, row["step_key"],
                              "step_blocked", None, None, {"reason": str(exc)})
                progressed = changed = True
                continue
            if not enabled:
                conn.execute(
                    "UPDATE scenario_steps SET status = 'skipped', reason = 'if evaluated to false', "
                    "finished_at = ? WHERE run_id = ? AND step_key = ?",
                    (at_iso, run_id, row["step_key"]),
                )
                _record_event(conn, at_iso, run_row["scenario_id"], run_id, row["step_key"],
                              "step_skipped", None, None, {"reason": "if evaluated to false"})
                progressed = changed = True
                continue

            if "matrix" in spec and row["matrix_index"] is None:
                try:
                    combos = scenario_format.expand_matrix(spec, ctx)
                except (templating.Unresolved, ValueError) as exc:
                    conn.execute(
                        "UPDATE scenario_steps SET status = 'blocked', reason = ? WHERE run_id = ? AND step_key = ?",
                        ("matrix error: " + str(exc), run_id, row["step_key"]),
                    )
                    _record_event(conn, at_iso, run_row["scenario_id"], run_id, row["step_key"],
                                  "step_blocked", None, None, {"reason": str(exc)})
                    progressed = changed = True
                    continue
                role, pinned = scenario_format.executor(spec)
                init_status = "waiting_human" if role == "human" else "ready"
                conn.execute("DELETE FROM scenario_steps WHERE run_id = ? AND step_key = ?", (run_id, row["step_key"]))
                for idx, combo in enumerate(combos):
                    inst_key = "%s.%d" % (spec["id"], idx)
                    conn.execute(
                        "INSERT INTO scenario_steps(run_id, step_key, step_id, position, matrix_index, matrix_json, "
                        "type, status, executor_role, executor_agent, started_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, inst_key, spec["id"], row["position"], idx,
                         scenario_format.canonical_json(combo), spec["type"], init_status, role, pinned,
                         at_iso if init_status == "waiting_human" else None),
                    )
                _record_event(conn, at_iso, run_row["scenario_id"], run_id, spec["id"],
                              "matrix_expanded", None, None, {"instances": len(combos)})
                progressed = changed = True
                break

            role, _ = scenario_format.executor(spec)
            if role == "richi":
                try:
                    res = _run_richi_step(
                        conn, api, database, run_row, spec, ctx,
                        step_rows=step_rows, project_path=project_path, runtime_io=runtime_io,
                        definition=definition,
                    )
                except (templating.Unresolved, ValueError, api.MemoryError) as exc:
                    conn.execute(
                        "UPDATE scenario_steps SET status = 'blocked', reason = ? WHERE run_id = ? AND step_key = ?",
                        (str(exc), run_id, row["step_key"]),
                    )
                    _record_event(conn, at_iso, run_row["scenario_id"], run_id, row["step_key"],
                                  "step_blocked", None, None, {"reason": str(exc)})
                else:
                    if res.get("status") == "skipped":
                        reason_txt = str(res.get("reason") or "all steps in block were skipped")
                        conn.execute(
                            "UPDATE scenario_steps SET status = 'skipped', reason = ?, started_at = ?, finished_at = ? "
                            "WHERE run_id = ? AND step_key = ?",
                            (reason_txt, at_iso, at_iso, run_id, row["step_key"]),
                        )
                        _record_event(conn, at_iso, run_row["scenario_id"], run_row["id"], row["step_key"],
                                      "step_skipped", None, "richi", {"reason": reason_txt})
                        progressed = changed = True
                        continue
                    conn.execute(
                        "UPDATE scenario_steps SET status = 'done', started_at = ?, finished_at = ?, result_json = ? "
                        "WHERE run_id = ? AND step_key = ?",
                        (at_iso, at_iso, json.dumps(res, ensure_ascii=False, separators=(",", ":")),
                         run_id, row["step_key"]),
                    )
                    _record_event(conn, at_iso, run_row["scenario_id"], run_id, row["step_key"],
                                  "step_done", None, "richi", {"summary": res.get("summary", "")[:300]})
                progressed = changed = True
            elif role == "human":
                conn.execute(
                    "UPDATE scenario_steps SET status = 'waiting_human', started_at = ? WHERE run_id = ? AND step_key = ?",
                    (at_iso, run_id, row["step_key"]),
                )
                _record_event(conn, at_iso, run_row["scenario_id"], run_id, row["step_key"],
                              "waiting_human", None, None, {})
                progressed = changed = True
            else:
                conn.execute(
                    "UPDATE scenario_steps SET status = 'ready' WHERE run_id = ? AND step_key = ?",
                    (run_id, row["step_key"]),
                )
                progressed = changed = True
        if not progressed:
            break

    step_rows = _load_steps(conn, run_id)
    if len(block_entries) != original_entries:
        set_run_meta(conn, run_id, {"block_entries": block_entries})
    new_status = _compute_run_status(run_row, step_rows, by_def)
    if new_status == "failed":
        _release_all_claims(conn, run_id)
        step_rows = _load_steps(conn, run_id)
    milestone = new_status != prev or changed
    if milestone or expired:
        conn.execute(
            "UPDATE scenario_runs SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
            (new_status, at_iso, run_id),
        )
        if new_status != prev:
            if new_status == "done":
                set_run_meta(conn, run_id, {"completed_at": at_iso})
            _record_event(conn, at_iso, run_row["scenario_id"], run_id, None,
                          "run_" + new_status, None, None, {"from": prev, "to": new_status})
        run_row = _load_run(conn, run_id, api)
    return run_row, step_rows, milestone


def _next_run_id(conn, scenario_id, at_dt):
    """Range-bounded, numeric sequence ID avoiding LIKE wildcards, rollover collisions and existing entries."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", scenario_id)[:40].strip("-") or "run"
    day = at_dt.strftime("%Y%m%d")
    prefix = "run-%s-%s-" % (safe, day)
    upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    rows = conn.execute(
        "SELECT id FROM scenario_runs WHERE id >= ? AND id < ?",
        (prefix, upper),
    ).fetchall()
    seq = 1
    for (existing,) in rows:
        tail = existing[len(prefix):]
        if tail.isdigit():
            seq = max(seq, int(tail) + 1)
    while True:
        candidate = "%s%04d" % (prefix, seq)
        if conn.execute("SELECT 1 FROM entries WHERE id = ?", ("task:scenario-" + candidate,)).fetchone() is None:
            return candidate
        seq += 1


# ---------------------------------------------------------------- public run operations


def start_run(conn, api, database, scenario_id, *, project_id=None, project_path=None, scope=None,
              raw_inputs=None, inputs_json=None, secrets_runtime=None, task_id=None, author=None,
              now_override=None, initial_run_meta=None, runtime_io=None):
    """Start a new run: validate inputs, freeze snapshot, create task entry, advance ready steps."""
    require_scenario_schema(conn, api)
    if project_id is not None:
        api.require_project(conn, project_id)
    if task_id is not None:
        task_id = scenario_tasks.validate_target_task(
            conn, api, task_id, project_id=project_id
        )["id"]
    try:
        record = scenarios.resolve(conn, scenario_id, project_id, scope=scope)
    except scenario_format.UnsupportedVersion as exc:
        raise _failure(api, str(exc), "unsupported_scenario") from exc
    except ValueError as exc:
        raise _failure(api, str(exc), "invalid_scenario") from exc
    if record is None:
        raise api.NotFoundError("Unknown scenario: " + scenario_id + "; see scenario list or scenario templates")

    try:
        definition = scenarios.expand(
            conn, record["definition"], project_id=project_id, parent_scope=record["scope"],
            eval_case=initial_run_meta if (initial_run_meta or {}).get("kind") == "eval" else None,
        )
    except LookupError as exc:
        raise api.NotFoundError(str(exc)) from exc
    except scenario_format.UnsupportedVersion as exc:
        raise _failure(api, str(exc), "unsupported_scenario") from exc
    except (scenario_format.FormatError, ValueError) as exc:
        raise _failure(api, str(exc), "invalid_scenario") from exc
    # R3-X1: fail fast when starting a workspace-wide run for a scenario with project-bound checks.
    if project_id is None and scenario_registry.requires_project(definition):
        raise _failure(
            api,
            "Scenario %s uses project-bound checks and requires --project or --project-path"
            % record["id"],
            "invalid_input",
        )
    try:
        provided = scenarios.parse_input_options(definition, raw_inputs, inputs_json)
        if secrets_runtime:
            validated_secrets = _validate_runtime_secrets(secrets_runtime, definition, api)
            provided.update(validated_secrets)
        _, redacted, missing, secret_names = scenarios.resolve_inputs(definition, provided)
    except scenario_format.FormatError as exc:
        raise _failure(api, str(exc), "invalid_input") from exc
    if missing:
        raise _failure(api, "Missing required input(s): " + ", ".join(missing), "missing_input", missing=missing)

    author = author or rules.current_author()
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)
    cand_id = runtime_io.get("new_run_id") if isinstance(runtime_io, dict) else None
    if cand_id and conn.execute("SELECT 1 FROM scenario_runs WHERE id = ?", (cand_id,)).fetchone() is None:
        run_id = cand_id
    else:
        run_id = _next_run_id(conn, record["id"], at_dt)
    is_eval_run = isinstance(initial_run_meta, dict) and initial_run_meta.get("kind") == "eval"
    task_entry_id = None if is_eval_run else ("task:scenario-" + run_id)

    # R2-J19 & R2-J24: filter by secret_names (not sentinel text) and require non-empty rendered title.
    title_ctx = {
        "inputs": {k: v for k, v in redacted.items() if k not in secret_names},
        "steps": {},
        "run": {"id": run_id},
        "project": {"path": str(project_path) if project_path else ""},
        "agent": {"id": author.agent or ""},
        "now": {"date": at_dt.strftime("%Y-%m-%d")},
    }
    if "run_title" in definition:
        try:
            run_title = _render_field(definition["run_title"], title_ctx, line=True,
                                      limit=scenario_format.MAX_TITLE, field="run_title", empty=False)
        except (templating.Unresolved, ValueError) as exc:
            raise _failure(api, str(exc), "invalid_input") from exc
    else:
        run_title = "%s: %s" % (definition["title"], run_id)

    run_meta = dict(initial_run_meta) if isinstance(initial_run_meta, dict) else {}
    if scope is not None:
        run_meta["definition_scope"] = scope
    run_meta["failed_retries"] = {}
    rk, parent_run_id, fork_from, meta_user_task_id, meta_json_str = split_run_meta(run_meta)
    persisted_user_task_id = task_id if task_id is not None else meta_user_task_id
    origin_unowned = 1 if (rk == "prod" and author.by is None) else 0
    initial_chat = None if origin_unowned else author.by
    initial_agent = None if origin_unowned else author.agent
    conn.execute(
        "INSERT INTO scenario_runs(id, scenario_id, scope, project_id, scenario_version, scenario_sha256, "
        "run_kind, parent_run_id, fork_from, origin_unowned, definition_json, inputs_json, meta_json, "
        "status, task_entry_id, user_task_id, created_by_chat, created_by_agent, "
        "created_at, updated_at, revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, 1)",
        (run_id, record["id"], record["scope"], project_id, record["version"], record["sha256"],
         rk, parent_run_id, fork_from, origin_unowned,
         json.dumps(definition, ensure_ascii=False, separators=(",", ":")),
         json.dumps(redacted, ensure_ascii=False, separators=(",", ":")),
         meta_json_str, task_entry_id, persisted_user_task_id,
         initial_chat, initial_agent, at_iso, at_iso),
    )
    for pos, step in enumerate(definition["steps"]):
        role, pinned = scenario_format.executor(step)
        conn.execute(
            "INSERT INTO scenario_steps(run_id, step_key, step_id, position, matrix_index, matrix_json, "
            "type, status, executor_role, executor_agent) VALUES (?, ?, ?, ?, NULL, NULL, ?, 'pending', ?, ?)",
            (run_id, step["id"], step["id"], pos, step["type"], role, pinned),
        )
    _record_event(conn, at_iso, record["id"], run_id, None, "run_started", author.by, author.agent,
                  {"version": record["version"], "scope": record["scope"], "inputs": redacted})

    if task_entry_id is not None:
        pre_run = _load_run(conn, run_id, api)
        pre_steps = _load_steps(conn, run_id)
        scenario_tasks.sync_run_task(conn, api, pre_run, pre_steps, definition, title=run_title, create=True)
    run_row, step_rows, _ = _advance(conn, api, database, run_id, project_path=project_path,
                                     agent=author.agent, now_override=at_dt, runtime_io=runtime_io)
    if task_entry_id is not None:
        scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)
    if task_id is not None and task_entry_id is not None:
        _safe_link_entries(
            conn, api,
            f"scn-task-{run_id}",
            task_entry_id, task_id,
            "related_to",
            f"Scenario run {run_id} executed for {task_id}",
            [{"reference": "scenario-run:" + run_id, "type": "scenario-run", "label": run_id}],
            knowledge_state="hypothesis",
        )
    return _format_status(run_row, step_rows, definition, view="scenario-run", run_meta=get_run_meta(conn, run_id))


def _check_cwd_containment(rendered_cwd, project_path):
    """Ensure rendered cwd is relative without traversal/.git/symlinks, and inside project_path when given."""
    clean, err = scenario_findings._safe_rel_repo_path(rendered_cwd)
    if err:
        raise ValueError("command.cwd: " + err)
    if project_path is None:
        return clean
    target, err = scenario_findings._check_rel_path_no_symlink_inside_root(project_path, clean)
    if err:
        raise ValueError("command.cwd: " + err)
    return target


def _render_step_payload(run_row, step_row, step_spec, ctx, definition, *, project_path=None, agent=None,
                         secrets_names=None, installed_skills=None):
    """Render a ready/claimed/waiting step for the agent to act on, enforcing C3/K1/I2/R2-J28."""
    step_ctx = dict(ctx)
    if step_row["matrix_json"]:
        step_ctx["matrix"] = json.loads(step_row["matrix_json"])
    secrets_names = secrets_names or set()

    title_ctx = dict(step_ctx, inputs={k: v for k, v in step_ctx["inputs"].items() if k not in secrets_names})
    title = step_spec.get("title", step_spec["id"])
    if "title" in step_spec:
        title = _render_field(step_spec["title"], title_ctx, line=True,
                              limit=scenario_format.MAX_TITLE, field="title", empty=False)

    kind = step_spec["type"]
    params = step_spec.get("params") or {}
    payload = {
        "key": step_row["step_key"],
        "id": step_spec["id"],
        "type": kind,
        "title": title,
        "status": step_row["status"],
        "executor": {"role": step_row["executor_role"], "agent": step_row["executor_agent"]},
    }
    if step_row["matrix_json"]:
        payload["matrix"] = json.loads(step_row["matrix_json"])
    if step_spec.get("hints"):
        payload["hints"] = step_spec["hints"]
    if step_spec.get("outputs"):
        payload["outputs"] = step_spec["outputs"]
    if step_spec.get("checks"):
        payload["checks"] = step_spec["checks"]

    if kind == "instruction":
        instruction = instruction_text(step_spec, run_row, definition)
        payload["text"] = render_instruction(instruction, step_ctx, definition)
    elif kind == "skill":
        chosen = scenarios.skill_for(params["skill"], agent)
        payload["skill"] = chosen
        if agent:
            if not chosen:
                payload["skill_warning"] = "No skill configured for agent %s on step %s" % (agent, step_spec["id"])
            elif installed_skills is not None and chosen not in installed_skills:
                payload["skill_warning"] = "Agent %s does not have skill %s installed" % (agent, chosen)
        if "instruction" in params:
            payload["instruction"] = _render_field(params["instruction"], step_ctx, line=False,
                                                   limit=templating.MAX_RENDERED, field="params.instruction")
    elif kind == "command":
        payload["command"] = _render_field(params["command"], step_ctx, line=True, limit=4000,
                                           field="params.command", empty=False, strict_format=True)
        payload["substituted_values"] = _substituted_values(params["command"], step_ctx, secrets_names)
        if "cwd" in params:
            rendered_cwd = _render_field(params["cwd"], title_ctx, line=True, limit=1000,
                                         field="params.cwd", empty=False, strict_format=True)
            payload["cwd"] = _check_cwd_containment(rendered_cwd, project_path)
        if "expect_exit" in params:
            payload["expect_exit"] = params["expect_exit"]
        if "tail_lines" in params:
            payload["tail_lines"] = params["tail_lines"]
    elif kind == "storage":
        payload["text"] = _render_field(params["text"], step_ctx, line=False,
                                        limit=templating.MAX_RENDERED, field="params.text", empty=False)
        if "artifact_id" in params:
            payload["artifact_id"] = _render_field(params["artifact_id"], title_ctx, line=True,
                                                   limit=120, field="params.artifact_id", empty=False)
        if "artifact_type" in params:
            payload["artifact_type"] = _render_field(params["artifact_type"], title_ctx, line=True,
                                                     limit=64, field="params.artifact_type", empty=False)
    elif kind == "gate":
        payload["question"] = _render_field(params["question"], title_ctx, line=False,
                                            limit=4000, field="params.question", empty=False)
        if "options" in params:
            payload["options"] = params["options"]
        if "allow_comment" in params:
            payload["allow_comment"] = params["allow_comment"]
    elif kind == "checklist":
        items = []
        for idx, item in enumerate(params["items"]):
            items.append({
                "index": idx,
                "text": _render_field(item["text"], title_ctx, line=True, limit=1000,
                                      field="params.items[%d].text" % idx, empty=False),
                "required": bool(item.get("required", False)),
            })
        payload["items"] = items
    return payload


def _block_step_and_commit(conn, api, run_row, definition, step_key, reason, author, active_agent, at_iso):
    """Persist blocked state cleanly and update run status/task entry (never raises to roll back) — R2-J02."""
    by_def = _step_by_id_map(definition)
    conn.execute(
        "UPDATE scenario_steps SET status = 'blocked', claimed_by_chat = NULL, claimed_by_agent = NULL, "
        "lease_until = NULL, reason = ? WHERE run_id = ? AND step_key = ?",
        (reason, run_row["id"], step_key),
    )
    _record_event(conn, at_iso, run_row["scenario_id"], run_row["id"], step_key,
                  "step_blocked", author.by, active_agent, {"reason": reason})
    step_rows = _load_steps(conn, run_row["id"])
    _revert_unowned_run_if_unclaimed(conn, run_row, step_rows)
    previous_status = run_row["status"]
    new_status = _compute_run_status(run_row, step_rows, by_def)
    conn.execute(
        "UPDATE scenario_runs SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
        (new_status, at_iso, run_row["id"]),
    )
    if new_status != previous_status:
        _record_event(conn, at_iso, run_row["scenario_id"], run_row["id"], None,
                      "run_" + new_status, author.by, active_agent, {"from": previous_status, "to": new_status})
    updated_run = _load_run(conn, run_row["id"], api)
    scenario_tasks.sync_run_task(conn, api, updated_run, step_rows, definition)
    return updated_run, step_rows


def _step_has_unchanged_no_dirty_git(spec):
    return any(
        c.get("kind") == "no_dirty_git" and (c.get("mode") or "unchanged") != "clean"
        for c in (spec.get("checks") or ())
    )


def _step_has_check(spec, kind):
    return any(c.get("kind") == kind for c in (spec.get("checks") or ()))


def _latest_claimed_fingerprint(conn, run_id, step_key):
    row = conn.execute(
        "SELECT detail_json FROM scenario_events "
        "WHERE run_id = ? AND step_key = ? AND action = 'claimed' "
        "ORDER BY id DESC LIMIT 1",
        (run_id, step_key),
    ).fetchone()
    if row is None or not row[0]:
        return None
    try:
        det = json.loads(row[0])
        return det.get("worktree_fingerprint") if isinstance(det, dict) else None
    except (ValueError, TypeError):
        return None


def _prepare_claim_baselines(api, step_row, spec, project_path, claim_fingerprint):
    """Enforce fail-fast --project-path on no_dirty_git(unchanged) and maintain per-worktree initial baselines."""
    baselines = _decode_baseline_fingerprints(step_row.get("baseline_fingerprints_json"))
    detail_patch = {}
    if _step_has_unchanged_no_dirty_git(spec):
        if project_path is None:
            raise _failure(
                api,
                "Step %s uses check no_dirty_git (unchanged) and requires --project-path when claiming"
                % step_row["step_key"],
                "invalid_input",
            )
        fp_info = claim_fingerprint if isinstance(claim_fingerprint, dict) else scenario_findings.compute_worktree_fingerprint(project_path)
        if not fp_info or fp_info.get("error") or not fp_info.get("fingerprint"):
            raise _failure(
                api,
                "Cannot snapshot worktree for no_dirty_git on step %s: %s"
                % (step_row["step_key"], (fp_info or {}).get("error") or "unknown git error"),
                "invalid_input",
            )
        wt_root = fp_info.get("worktree_root") or str(Path(project_path).resolve())
        baselines.setdefault(wt_root, fp_info["fingerprint"])
        detail_patch["worktree_root"] = wt_root
        detail_patch["worktree_fingerprint"] = baselines[wt_root]
    elif _step_has_check(spec, "no_dirty_git") and project_path is not None:
        fp_info = claim_fingerprint if isinstance(claim_fingerprint, dict) else scenario_findings.compute_worktree_fingerprint(project_path)
        if fp_info and fp_info.get("fingerprint"):
            detail_patch["worktree_fingerprint"] = fp_info["fingerprint"]
        elif fp_info and fp_info.get("error"):
            detail_patch["worktree_fingerprint_error"] = fp_info["error"]
    return baselines, detail_patch


def _attach_artifact_task_hint(rendered, run_row, prefix):
    """Keep run artifacts separate from the linked user's decision journal."""
    if run_row["project_id"] is not None and run_row["task_entry_id"] is not None:
        proj = shlex.quote(run_row["project_id"])
        rendered["artifact_task_id"] = run_row["task_entry_id"]
        rendered["artifact_put_hint"] = "%sartifact put PATH --id ARTIFACT_ID --title TITLE --type report --base 0 --project %s --task %s --request-id REQ_ID" % (
            prefix, proj, shlex.quote(run_row["task_entry_id"]),
        )
        if run_row["run_kind"] == "prod" and run_row["user_task_id"] is not None:
            task = shlex.quote(run_row["user_task_id"])
            rendered["user_task_id"] = run_row["user_task_id"]
            rendered["checkpoint_hint"] = "%scheckpoint list %s --project %s" % (prefix, task, proj)
            if run_row["scenario_id"] == "engineering-research":
                action = {
                    "formulate_hypotheses": "Use checkpoint check to compare conditions with rejected trials before retrying.",
                    "run_experiment": "Check for an existing trial with checkpoint resume. For an approved new trial, "
                                      "use checkpoint put to record in_progress, conditions, sources, next_step and "
                                      "any cleanup_experiment before the work can be interrupted.",
                    "finalize_and_cleanup": "Use checkpoint put to append the supported conclusion with the current "
                                            "base, sources and reconsideration conditions. Review checkpoint report.",
                }.get(rendered["id"])
                if action:
                    rendered["checkpoint_guidance"] = action


def next_step(conn, api, database, run_id, *, claim=False, step_key=None, checked_project=None,
              project_path=None, agent=None, author=None, secrets_runtime=None, expected_revision=None,
              installed_skills=_UNSET, claim_fingerprint=None, runtime_io=None, now_override=None):
    """Return the next actionable step for this agent/chat; with claim=True, acquire a 30m lease."""
    require_scenario_schema(conn, api)
    author = author or rules.current_author()
    active_agent = agent or author.agent
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)

    run_check = _load_run(conn, run_id, api)
    _check_run_project(run_check, checked_project, api)
    _check_expected_revision(run_check, expected_revision, api)
    definition = json.loads(run_check["definition_json"])
    validated_secrets = _validate_runtime_secrets(secrets_runtime, definition, api)

    run_row, step_rows, task_milestone = _advance(conn, api, database, run_id, project_path=project_path,
                                                  agent=active_agent, now_override=at_dt, runtime_io=runtime_io)
    if task_milestone:
        scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)

    if run_row["status"] in ("done", "failed", "cancelled", "paused"):
        return {"view": "scenario-next", "run_id": run_id, "run_status": run_row["status"],
                "step": None, "waiting_human": [], "parallel_ready": []}

    by_def = _step_by_id_map(definition)
    input_specs = definition.get("inputs") or {}
    secret_names = {name for name, spec in input_specs.items() if spec["type"] == "secret"}

    # R2-J05 & R3-I13: exact ownership match + consistent agent filter when --agent overrides.
    mine = [
        row for row in step_rows
        if row["status"] == "claimed"
        and row["claimed_by_chat"] == author.by
        and (not active_agent or row["executor_agent"] is None or row["executor_agent"] == active_agent)
    ]
    ready_for_me = [
        row for row in step_rows
        if row["status"] == "ready"
        and row["executor_role"] == "agent"
        and (row["executor_agent"] is None or row["executor_agent"] == active_agent)
    ]
    waiting_human = [row for row in step_rows if row["status"] == "waiting_human"]
    waiting_other_agent = [
        {"key": row["step_key"], "agent": row["executor_agent"]}
        for row in step_rows
        if row["status"] == "ready" and row["executor_agent"] is not None and row["executor_agent"] != active_agent
    ]

    if step_key is not None:
        chosen = next((row for row in step_rows if row["step_key"] == step_key), None)
        if chosen is None:
            raise api.NotFoundError("Unknown step %s in run %s" % (step_key, run_id))
        if chosen["status"] == "claimed" and chosen["claimed_by_chat"] != author.by:
            raise _failure(api, "Step %s is claimed by another chat" % step_key, "conflict")
        if chosen["status"] not in ("ready", "claimed", "waiting_human"):
            raise _failure(api, "Step %s is %s, not actionable" % (step_key, chosen["status"]), "invalid_state")
        if chosen["executor_agent"] and chosen["executor_agent"] != active_agent:
            raise _failure(api, "Step %s is pinned to agent %s" % (step_key, chosen["executor_agent"]), "agent_mismatch")
    else:
        chosen = mine[0] if mine else (ready_for_me[0] if ready_for_me else (waiting_human[0] if waiting_human else None))

    if chosen is None:
        return {
            "view": "scenario-next",
            "run_id": run_id,
            "run_status": run_row["status"],
            "step": None,
            "parallel_ready": [],
            "waiting_human": [],
            "waiting_other_agent": waiting_other_agent,
            "blocked": [{"key": row["step_key"], "reason": row["reason"]} for row in step_rows if row["status"] == "blocked"],
        }

    ctx = _context(run_row, step_rows, definition, project_path=project_path, agent=active_agent,
                   now_dt=at_dt, secrets_runtime=validated_secrets)
    spec = by_def[chosen["step_id"]]
    claim_baselines = None
    claim_patch = None
    if claim and chosen["executor_role"] == "agent":
        claim_baselines, claim_patch = _prepare_claim_baselines(api, chosen, spec, project_path, claim_fingerprint)
    if spec["type"] == "skill":
        installed = scenarios.installed_skills(active_agent) if installed_skills is _UNSET else installed_skills
    else:
        installed = None
    try:
        rendered = _render_step_payload(run_row, chosen, spec, ctx, definition, project_path=project_path,
                                        agent=active_agent, secrets_names=secret_names, installed_skills=installed)
    except templating.Unresolved as exc:
        if exc.path.startswith("inputs.") and exc.path.split(".", 1)[1] in secret_names:
            return {
                "view": "scenario-next",
                "run_id": run_id,
                "run_status": run_row["status"],
                "step": {"key": chosen["step_key"], "id": spec["id"], "type": spec["type"], "status": chosen["status"]},
                "missing_secret": exc.path.split(".", 1)[1],
                "note": "Prefer --secret-env %s=ENV_VAR (or --secret %s=VALUE); secret values are never stored." % (
                    exc.path.split(".", 1)[1], exc.path.split(".", 1)[1]),
            }
        # R2-J02: commit blocked status cleanly instead of raising out of the transaction.
        reason = "unresolved value: " + str(exc)
        updated_run, updated_steps = _block_step_and_commit(
            conn, api, run_row, definition, chosen["step_key"], reason, author, active_agent, at_iso)
        return {
            "view": "scenario-next",
            "run_id": run_id,
            "run_status": updated_run["status"],
            "step": None,
            "blocked_step": {"key": chosen["step_key"], "reason": reason},
            "blocked": [{"key": r["step_key"], "reason": r["reason"]} for r in updated_steps if r["status"] == "blocked"],
            "parallel_ready": [r["step_key"] for r in updated_steps if r["status"] == "ready" and r["executor_role"] == "agent"],
            "waiting_human": [r["step_key"] for r in updated_steps if r["status"] == "waiting_human"],
        }
    except ValueError as exc:
        reason = str(exc)
        updated_run, updated_steps = _block_step_and_commit(
            conn, api, run_row, definition, chosen["step_key"], reason, author, active_agent, at_iso)
        return {
            "view": "scenario-next",
            "run_id": run_id,
            "run_status": updated_run["status"],
            "step": None,
            "blocked_step": {"key": chosen["step_key"], "reason": reason},
            "blocked": [{"key": r["step_key"], "reason": r["reason"]} for r in updated_steps if r["status"] == "blocked"],
            "parallel_ready": [r["step_key"] for r in updated_steps if r["status"] == "ready" and r["executor_role"] == "agent"],
            "waiting_human": [r["step_key"] for r in updated_steps if r["status"] == "waiting_human"],
        }

    if claim and chosen["executor_role"] == "agent":
        lease_until = _format_iso(at_dt + timedelta(seconds=LEASE_SECONDS))
        encoded_baselines = _encode_baseline_fingerprints(claim_baselines)
        if chosen["status"] == "ready":
            claim_detail = {"lease_until": lease_until}
            if claim_patch:
                claim_detail.update(claim_patch)
            if project_path is None and any(
                c["kind"] in scenario_registry.PROJECT_BOUND_CHECKS for c in (spec.get("checks") or ())
            ):
                rendered["project_path_warning"] = (
                    "Step has project-bound checks; pass --project-path when calling scenario report."
                )
            conn.execute(
                "UPDATE scenario_steps SET status = 'claimed', claimed_by_chat = ?, claimed_by_agent = ?, "
                "lease_until = ?, baseline_fingerprints_json = ?, stop_continuations = 0, "
                "attempts = attempts + 1, started_at = COALESCE(started_at, ?) "
                "WHERE run_id = ? AND step_key = ?",
                (author.by, active_agent, lease_until, encoded_baselines, at_iso, run_id, chosen["step_key"]),
            )
            _adopt_unowned_run_if_needed(conn, run_row, author.by, active_agent, pre_steps=step_rows)
            conn.execute("UPDATE scenario_runs SET updated_at = ?, revision = revision + 1 WHERE id = ?", (at_iso, run_id))
            _record_event(conn, at_iso, run_row["scenario_id"], run_id, chosen["step_key"],
                          "claimed", author.by, active_agent, claim_detail)
        else:
            conn.execute(
                "UPDATE scenario_steps SET lease_until = ?, baseline_fingerprints_json = ? "
                "WHERE run_id = ? AND step_key = ?",
                (lease_until, encoded_baselines, run_id, chosen["step_key"]),
            )
            _adopt_unowned_run_if_needed(conn, run_row, author.by, active_agent, pre_steps=step_rows)
            conn.execute("UPDATE scenario_runs SET updated_at = ?, revision = revision + 1 WHERE id = ?", (at_iso, run_id))
        rendered["status"] = "claimed"
        rendered["lease_until"] = lease_until

    prefix = ("richi --project-path %s " % shlex.quote(str(project_path))) if project_path else "richi "
    if chosen["executor_role"] == "human":
        rendered["answer_command"] = "%sscenario answer %s %s VALUE" % (prefix, run_id, chosen["step_key"])
    else:
        rendered["report_command"] = "%sscenario report %s %s --json -" % (prefix, run_id, chosen["step_key"])
        _attach_artifact_task_hint(rendered, run_row, prefix)
        if spec["type"] == "storage":
            rendered["storage"] = build_storage_step_context(conn, run_row, rendered, prefix)

    parallel_ready = [row["step_key"] for row in ready_for_me if row["step_key"] != chosen["step_key"]]
    return {
        "view": "scenario-next",
        "run_id": run_id,
        "run_status": run_row["status"],
        "step": rendered,
        "parallel_ready": parallel_ready,
        "waiting_human": [row["step_key"] for row in waiting_human if row["step_key"] != chosen["step_key"]],
        "waiting_other_agent": waiting_other_agent,
    }


def claim_step(conn, api, database, run_id, step_key, *, checked_project=None, project_path=None,
               agent=None, author=None, secrets_runtime=None, expected_revision=None,
               installed_skills=_UNSET, claim_fingerprint=None, runtime_io=None, now_override=None):
    """Claim a specific ready step and return its rendered payload (supporting single-chat parallel fan-out, R2-J11)."""
    require_scenario_schema(conn, api)
    author = author or rules.current_author()
    active_agent = agent or author.agent
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)

    run_check = _load_run(conn, run_id, api)
    _check_run_project(run_check, checked_project, api)
    _check_expected_revision(run_check, expected_revision, api)
    definition = json.loads(run_check["definition_json"])
    validated_secrets = _validate_runtime_secrets(secrets_runtime, definition, api)

    run_row, step_rows, task_milestone = _advance(conn, api, database, run_id, project_path=project_path,
                                                  agent=active_agent, now_override=at_dt, runtime_io=runtime_io)
    if task_milestone:
        scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)
    if run_row["status"] in ("paused", "cancelled", "done", "failed"):
        raise _failure(api, "Run %s is %s and cannot claim steps" % (run_id, run_row["status"]), "invalid_state")

    step = next((row for row in step_rows if row["step_key"] == step_key), None)
    if step is None:
        raise api.NotFoundError("Unknown step %s in run %s" % (step_key, run_id))
    if step["executor_role"] != "agent":
        raise _failure(api, "Step %s is performed by %s, not an agent" % (step_key, step["executor_role"]), "invalid_state")
    if step["executor_agent"] and step["executor_agent"] != active_agent:
        raise _failure(api, "Step %s is pinned to agent %s" % (step_key, step["executor_agent"]), "agent_mismatch")
    if step["status"] == "claimed":
        if step["claimed_by_chat"] != author.by:
            raise _failure(api, "Step %s is already claimed by %s" % (step_key, step["claimed_by_chat"] or "another caller"), "conflict")
    elif step["status"] != "ready":
        raise _failure(api, "Step %s is %s, not ready" % (step_key, step["status"]), "invalid_state")

    by_def = _step_by_id_map(definition)
    spec = by_def[step["step_id"]]
    claim_baselines, claim_patch = _prepare_claim_baselines(api, step, spec, project_path, claim_fingerprint)
    secret_names = {name for name, s in (definition.get("inputs") or {}).items() if s["type"] == "secret"}
    ctx = _context(run_row, step_rows, definition, project_path=project_path, agent=active_agent,
                   now_dt=at_dt, secrets_runtime=validated_secrets)
    if spec["type"] == "skill":
        installed = scenarios.installed_skills(active_agent) if installed_skills is _UNSET else installed_skills
    else:
        installed = None
    try:
        rendered = _render_step_payload(run_row, step, spec, ctx, definition, project_path=project_path,
                                        agent=active_agent, secrets_names=secret_names, installed_skills=installed)
    except templating.Unresolved as exc:
        if exc.path.startswith("inputs.") and exc.path.split(".", 1)[1] in secret_names:
            return {
                "status": "missing_secret", "run_id": run_id, "step_key": step_key,
                "missing_secret": exc.path.split(".", 1)[1],
                "note": "Prefer --secret-env %s=ENV_VAR (or --secret %s=VALUE); secret values are never stored." % (
                    exc.path.split(".", 1)[1], exc.path.split(".", 1)[1]),
            }
        reason = "unresolved value: " + str(exc)
        updated_run, _ = _block_step_and_commit(conn, api, run_row, definition, step_key, reason, author, active_agent, at_iso)
        return {"status": "blocked", "run_id": run_id, "step_key": step_key,
                "run_status": updated_run["status"], "reason": reason}
    except ValueError as exc:
        reason = str(exc)
        updated_run, _ = _block_step_and_commit(conn, api, run_row, definition, step_key, reason, author, active_agent, at_iso)
        return {"status": "blocked", "run_id": run_id, "step_key": step_key,
                "run_status": updated_run["status"], "reason": reason}

    lease_until = _format_iso(at_dt + timedelta(seconds=LEASE_SECONDS))
    if step["status"] == "ready":
        claim_detail = {"lease_until": lease_until}
        if claim_patch:
            claim_detail.update(claim_patch)
        if project_path is None and any(
            c["kind"] in scenario_registry.PROJECT_BOUND_CHECKS for c in (spec.get("checks") or ())
        ):
            rendered["project_path_warning"] = (
                "Step has project-bound checks; pass --project-path when calling scenario report."
            )
        conn.execute(
            "UPDATE scenario_steps SET status = 'claimed', claimed_by_chat = ?, claimed_by_agent = ?, "
            "lease_until = ?, baseline_fingerprints_json = ?, stop_continuations = 0, "
            "attempts = attempts + 1, started_at = COALESCE(started_at, ?) "
            "WHERE run_id = ? AND step_key = ?",
            (author.by, active_agent, lease_until, _encode_baseline_fingerprints(claim_baselines), at_iso, run_id, step_key),
        )
        _adopt_unowned_run_if_needed(conn, run_row, author.by, active_agent, pre_steps=step_rows)
        conn.execute("UPDATE scenario_runs SET updated_at = ?, revision = revision + 1 WHERE id = ?", (at_iso, run_id))
        _record_event(conn, at_iso, run_row["scenario_id"], run_id, step_key, "claimed", author.by, active_agent,
                      claim_detail)
    else:
        conn.execute(
            "UPDATE scenario_steps SET lease_until = ?, baseline_fingerprints_json = ? "
            "WHERE run_id = ? AND step_key = ?",
            (lease_until, _encode_baseline_fingerprints(claim_baselines), run_id, step_key),
        )
        _adopt_unowned_run_if_needed(conn, run_row, author.by, active_agent, pre_steps=step_rows)
        conn.execute("UPDATE scenario_runs SET updated_at = ?, revision = revision + 1 WHERE id = ?", (at_iso, run_id))

    prefix = ("richi --project-path %s " % shlex.quote(str(project_path))) if project_path else "richi "
    rendered["status"] = "claimed"
    rendered["lease_until"] = lease_until
    rendered["report_command"] = "%sscenario report %s %s --json -" % (prefix, run_id, step_key)
    _attach_artifact_task_hint(rendered, run_row, prefix)
    if spec["type"] == "storage":
        rendered["storage"] = build_storage_step_context(conn, run_row, rendered, prefix)
    return {"status": "claimed", "run_id": run_id, "step_key": step_key, "lease_until": lease_until, "step": rendered}


def release_step(conn, api, run_id, step_key, *, checked_project=None, project_path=None, author=None,
                 expected_revision=None, release_fingerprint=None, now_override=None):
    require_scenario_schema(conn, api)
    author = author or rules.current_author()
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)
    run_row = _load_run(conn, run_id, api)
    _check_run_project(run_row, checked_project, api)
    _check_expected_revision(run_row, expected_revision, api)
    if run_row["status"] in ("paused", "cancelled", "done", "failed"):
        raise _failure(api, "Run %s is %s and cannot release steps" % (run_id, run_row["status"]), "invalid_state")
    step = conn.execute("SELECT * FROM scenario_steps WHERE run_id = ? AND step_key = ?", (run_id, step_key)).fetchone()
    if step is None:
        raise api.NotFoundError("Unknown step %s in run %s" % (step_key, run_id))
    if step["status"] != "claimed":
        raise _failure(api, "Step %s is %s, not claimed" % (step_key, step["status"]), "invalid_state")
    if step["claimed_by_chat"] != author.by:
        raise _failure(api, "Step %s is claimed by another chat (%s)" % (step_key, step["claimed_by_chat"] or "anonymous"), "conflict")
    definition = json.loads(run_row["definition_json"])
    spec = _step_by_id_map(definition).get(step["step_id"]) or {}
    baselines = _decode_baseline_fingerprints(step["baseline_fingerprints_json"])
    if project_path is not None and _step_has_unchanged_no_dirty_git(spec):
        fp_info = release_fingerprint if isinstance(release_fingerprint, dict) else scenario_findings.compute_worktree_fingerprint(project_path)
        wt_root = (fp_info.get("worktree_root") if isinstance(fp_info, dict) else None) or str(Path(project_path).resolve())
        expected_fp = baselines.get(wt_root)
        if expected_fp is None and (not fp_info or fp_info.get("error")) and wt_root:
            wt_parents = set(Path(wt_root).parents)
            for b_root, b_fp in baselines.items():
                if Path(b_root) in wt_parents:
                    expected_fp = b_fp
                    break
        if expected_fp is not None:
            if not fp_info or fp_info.get("error") or fp_info.get("fingerprint") != expected_fp:
                reason = (
                    "check no_dirty_git (unchanged) failed on release: repository worktree changed during claimed step; "
                    "revert changes or run richi scenario retry"
                )
                updated_run, _ = _block_step_and_commit(
                    conn, api, run_row, definition, step_key, reason, author, author.agent, at_iso
                )
                return {
                    "status": "blocked", "run_id": run_id, "step_key": step_key,
                    "run_status": updated_run["status"], "reason": reason,
                }
            baselines.pop(wt_root, None)
    conn.execute(
        "UPDATE scenario_steps SET status = 'ready', claimed_by_chat = NULL, claimed_by_agent = NULL, "
        "lease_until = NULL, baseline_fingerprints_json = ?, stop_continuations = 0 WHERE run_id = ? AND step_key = ?",
        (_encode_baseline_fingerprints(baselines), run_id, step_key),
    )
    _expire_leases(conn, run_row, _load_steps(conn, run_id), at_dt, at_iso)
    _revert_unowned_run_if_unclaimed(conn, run_row)
    conn.execute("UPDATE scenario_runs SET updated_at = ?, revision = revision + 1 WHERE id = ?", (at_iso, run_id))
    _record_event(conn, at_iso, run_row["scenario_id"], run_id, step_key, "released", author.by, author.agent, {})
    return {"status": "released", "run_id": run_id, "step_key": step_key}


# ---------------------------------------------------------------- report validation


def _verify_file_exists_io(rel_path, project_path):
    """Read-only filesystem verification for file_exists (anchored O_NOFOLLOW + .git-safe inside project_path)."""
    clean, err = scenario_findings._safe_rel_repo_path(rel_path)
    if err:
        return "check file_exists failed: " + err
    if project_path is None:
        return "check file_exists requires --project-path to verify " + clean
    opened, open_err = scenario_findings._open_regular_inside_root(project_path, clean)
    if open_err:
        return "check file_exists failed: " + open_err
    fd, _st = opened
    import os
    os.close(fd)
    return None


def _verify_git_evidence_io(evidence, project_path):
    """Hardened read-only Git verification for ALL git evidence items using git_evidence._git (R2-J03, R3-I7)."""
    git_items = [item for item in evidence if isinstance(item, dict) and item.get("type") == "git"]
    if not git_items:
        return ["check evidence_git failed: report.evidence needs a git revision"]
    if len(git_items) > MAX_GIT_EVIDENCE:
        return ["check evidence_git failed: at most %d git evidence items allowed (got %d)" % (
            MAX_GIT_EVIDENCE, len(git_items))]
    if project_path is None:
        return ["check evidence_git requires --project-path to verify git revision(s)"]
    reasons = []
    valid_revs = []
    seen = set()
    for index, item in enumerate(git_items):
        raw_rev = item.get("revision")
        if not isinstance(raw_rev, str) or not raw_rev.strip():
            reasons.append("check evidence_git failed: evidence[%d].revision must be nonempty text" % index)
            continue
        rev = raw_rev.strip()
        if "\x00" in rev or rev.startswith("-") or not _GIT_REV.fullmatch(rev):
            reasons.append("check evidence_git failed: invalid git revision syntax: %r" % rev[:80])
            continue
        if rev not in seen:
            seen.add(rev)
            valid_revs.append(rev)
    if valid_revs:
        with git_evidence.operation_deadline(time.monotonic() + git_evidence.TIMEOUT):
            for rev in valid_revs:
                try:
                    _out, returncode = git_evidence._git(
                        Path(project_path),
                        ["rev-parse", "--verify", "--quiet", "--end-of-options", rev + "^{commit}"],
                        allowed=(0, 1),
                    )
                except (git_evidence.GitEvidenceError, OSError) as exc:
                    reasons.append("check evidence_git failed: " + str(exc))
                    continue
                if returncode != 0:
                    reasons.append("check evidence_git failed: revision not found in repository: " + rev)
    return reasons


def _eval_findings_rev(conn, run_id):
    meta = get_run_meta(conn, run_id)
    if (meta.get("kind") == "eval" or meta.get("case_id") is not None) and meta.get("head_rev"):
        return str(meta["head_rev"])
    return None


def prepare_report_preflight(conn, api, run_id, step_key, report, *, checked_project=None, project_path=None,
                             author=None, now_dt=None):
    """Load DB context for read-only report checks inside a brief read transaction (R2-J03, R3-I2, R3-C2)."""
    if not scenario_registry.has_scenario_tables(conn):
        return None
    if not isinstance(report, dict) or report.get("status") != "done":
        return None
    row = conn.execute("SELECT * FROM scenario_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    run_row = dict(row)
    if run_row["status"] in ("paused", "cancelled", "done", "failed"):
        return None
    if checked_project is not None and run_row["project_id"] != checked_project:
        return None
    definition = json.loads(run_row["definition_json"])
    step_rows = _load_steps(conn, run_id)
    step = next((r for r in step_rows if r["step_key"] == step_key), None)
    if step is None or step["status"] != "claimed":
        return None
    at_dt = now_dt if now_dt is not None else _now_dt(api)
    if author is not None and step["claimed_by_chat"] != author.by:
        return None
    if step["lease_until"] and _parse_iso(step["lease_until"]) <= at_dt:
        return None
    spec = _step_by_id_map(definition).get(step["step_id"])
    if spec is None:
        return None
    checks = spec.get("checks") or []
    if not any(c["kind"] in scenario_registry.PROJECT_BOUND_CHECKS for c in checks):
        return None
    ctx = _context(run_row, step_rows, definition, project_path=project_path,
                   agent=author.agent if author is not None else None, now_dt=at_dt)
    step_ctx = dict(ctx)
    if step["matrix_json"]:
        step_ctx["matrix"] = json.loads(step["matrix_json"])
    return {
        "project_path": str(project_path) if project_path is not None else None,
        "findings_rev": _eval_findings_rev(conn, run_id),
        "checks": checks,
        "step_ctx": step_ctx,
        "evidence": report.get("evidence") if isinstance(report.get("evidence"), list) else [],
        "data": report.get("data") if isinstance(report.get("data"), dict) else {},
    }


def run_report_preflight_io(prepared):
    """Run read-only filesystem/git report checks completely outside any SQLite transaction (R2-J03, R3-I2, R3-A3)."""
    if prepared is None:
        return None
    project_path = prepared["project_path"]
    findings_rev = prepared.get("findings_rev")
    step_ctx = prepared["step_ctx"]
    evidence = prepared["evidence"]
    data = prepared.get("data") if isinstance(prepared.get("data"), dict) else {}
    io_results = {
        "project_path": project_path,
        "findings_rev": findings_rev,
        "file_exists": {},
        "evidence": evidence,
        "evidence_git": None,
        "worktree": None,
        "data": data,
        "findings_grounded": {},
    }
    for check in prepared["checks"]:
        if check["kind"] == "file_exists":
            try:
                rel_path = _render_field(check["path"], step_ctx, line=True,
                                         limit=scenario_format.MAX_PROJECT_PATH, field="check.file_exists", empty=False)
            except (templating.Unresolved, ValueError):
                continue
            if rel_path not in io_results["file_exists"]:
                io_results["file_exists"][rel_path] = _verify_file_exists_io(rel_path, project_path)
        elif check["kind"] == "evidence_git" and io_results["evidence_git"] is None:
            if len(evidence) <= MAX_EVIDENCE_ITEMS:
                io_results["evidence_git"] = _verify_git_evidence_io(evidence, project_path)
        elif check["kind"] == "no_dirty_git" and io_results["worktree"] is None:
            io_results["worktree"] = scenario_findings.compute_worktree_fingerprint(project_path)
        elif check["kind"] == "findings_grounded":
            path = check.get("path") or "findings"
            if path not in io_results["findings_grounded"]:
                found, val = _lookup_dotted(data, path)
                if not found:
                    io_results["findings_grounded"][path] = [f"check findings_grounded failed: missing data.{path}"]
                else:
                    io_results["findings_grounded"][path] = scenario_findings.verify_findings_grounded_io(
                        val, project_path, path_label=path, rev=findings_rev
                    )
    return io_results


def preflight_report_checks(conn, api, run_id, step_key, report, *, checked_project=None, project_path=None,
                            author=None, now_dt=None):
    """Convenience wrapper combining prepare_report_preflight and run_report_preflight_io."""
    return run_report_preflight_io(
        prepare_report_preflight(conn, api, run_id, step_key, report,
                                 checked_project=checked_project, project_path=project_path,
                                 author=author, now_dt=now_dt)
    )


def _validate_report(report, step_row, step_spec, ctx, project_path, preflight_io=None, claimed_fingerprint=None,
                     findings_rev=None, *, conn=None, run_row=None, baselines_by_root=None):
    """Return list of failure reasons (empty means report is accepted)."""
    reasons = []
    if not isinstance(report, dict):
        return ["report must be a JSON object"]
    status = report.get("status")
    if status not in ("done", "failed"):
        return ["report.status must be 'done' or 'failed'"]
    try:
        encoded = json.dumps(report, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        return ["report must be valid finite JSON"]
    if len(encoded) > MAX_REPORT_BYTES:
        return ["report is larger than %d bytes" % MAX_REPORT_BYTES]

    summary = report.get("summary")
    if status == "done" and (not isinstance(summary, str) or not summary.strip()):
        reasons.append("report.summary must be nonempty text when status is done")
    elif summary is not None and not isinstance(summary, str):
        reasons.append("report.summary must be text")
    elif isinstance(summary, str) and "\x00" in summary:
        reasons.append("report.summary must not contain NUL bytes")

    # R2-J17 & R2-J24: validate reason BEFORE the failed early return.
    reason_val = report.get("reason")
    if reason_val is not None:
        if not isinstance(reason_val, str):
            reasons.append("report.reason must be text")
        elif "\x00" in reason_val:
            reasons.append("report.reason must not contain NUL bytes")
        elif len(reason_val) > MAX_REASON:
            reasons.append("report.reason is longer than %d characters" % MAX_REASON)

    data = report.get("data")
    if data is not None and not isinstance(data, dict):
        reasons.append("report.data must be a JSON object")
        data = {}
    else:
        data = data or {}
        if data:
            try:
                scenario_format._shallow(data, "report.data")
            except scenario_format.FormatError as exc:
                reasons.append(str(exc))

    files = report.get("files")
    if files is not None and (not isinstance(files, list) or not all(isinstance(item, str) and "\x00" not in item for item in files)):
        reasons.append("report.files must be a list of paths without NUL bytes")
        files = []
    files = files or []

    reasons.extend(scenario_artifacts.validate_report_artifacts(conn, report, run_row))

    evidence_overflow = False
    evidence = report.get("evidence")
    if evidence is not None and (not isinstance(evidence, list) or not all(isinstance(item, dict) for item in evidence)):
        reasons.append("report.evidence must be a list of objects")
        evidence = []
        evidence_overflow = True
    else:
        evidence = evidence or []
        if len(evidence) > MAX_EVIDENCE_ITEMS:
            reasons.append("report.evidence may contain at most %d items" % MAX_EVIDENCE_ITEMS)
            evidence = []
            evidence_overflow = True
        elif evidence:
            try:
                scenario_format._shallow(evidence, "report.evidence")
            except scenario_format.FormatError as exc:
                reasons.append(str(exc))

    raw_exit = report.get("exit_code")
    if raw_exit is not None and (isinstance(raw_exit, bool) or not isinstance(raw_exit, int) or not (-255 <= raw_exit <= 65535)):
        reasons.append("report.exit_code must be an integer between -255 and 65535")

    if status == "failed":
        return reasons

    reasons.extend(scenario_format.output_contract_errors(step_spec.get("outputs") or {}, data, files))

    exit_code = report.get("exit_code")
    if exit_code is None and "exit_code" in data:
        exit_code = data["exit_code"]
    explicit_exit_checks = {c["expect"] for c in (step_spec.get("checks") or []) if c["kind"] == "exit_code"}
    if step_spec["type"] == "command" and "expect_exit" in (step_spec.get("params") or {}):
        expected = step_spec["params"]["expect_exit"]
        if expected not in explicit_exit_checks:
            if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code != expected:
                reasons.append("exit_code must be %d (got %r)" % (expected, exit_code))

    step_ctx = dict(ctx)
    if step_row["matrix_json"]:
        step_ctx["matrix"] = json.loads(step_row["matrix_json"])
    expected_root = str(project_path) if project_path is not None else None
    preflight_matches_root = (
        preflight_io is not None and preflight_io.get("project_path") == expected_root
    )

    for check in step_spec.get("checks") or []:
        kind = check["kind"]
        if kind == "data_required":
            found, val = _lookup_dotted(data, check["path"])
            if not found or val is None:
                reasons.append("check data_required failed: missing data." + check["path"])
        elif kind == "min_items":
            found, val = _lookup_dotted(data, check["path"])
            if not found or not isinstance(val, list) or len(val) < check["count"]:
                reasons.append("check min_items failed: data.%s needs at least %d item(s)" % (
                    check["path"], check["count"]))
        elif kind == "exit_code":
            if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code != check["expect"]:
                reasons.append("check exit_code failed: expected %d, got %r" % (check["expect"], exit_code))
        elif kind == "file_exists":
            try:
                rel_path = _render_field(check["path"], step_ctx, line=True,
                                         limit=scenario_format.MAX_PROJECT_PATH, field="check.file_exists", empty=False)
            except (templating.Unresolved, ValueError) as exc:
                reasons.append("check file_exists failed: " + str(exc))
            else:
                if preflight_matches_root and rel_path in (preflight_io.get("file_exists") or {}):
                    err = preflight_io["file_exists"][rel_path]
                else:
                    err = _verify_file_exists_io(rel_path, project_path)
                if err:
                    reasons.append(err)
        elif kind == "evidence_git":
            if not evidence_overflow:
                if (preflight_matches_root and preflight_io.get("evidence_git") is not None
                        and preflight_io.get("evidence") == evidence):
                    reasons.extend(preflight_io["evidence_git"])
                else:
                    reasons.extend(_verify_git_evidence_io(evidence, project_path))
        elif kind == "no_dirty_git":
            mode = check.get("mode") or "unchanged"
            if project_path is None:
                reasons.append("check no_dirty_git requires --project-path to verify repository worktree")
                continue
            wt = preflight_io.get("worktree") if (preflight_matches_root and preflight_io.get("worktree") is not None) else None
            if wt is None:
                wt = scenario_findings.compute_worktree_fingerprint(project_path)
            if wt.get("error"):
                reasons.append("check no_dirty_git failed: " + wt["error"])
            elif mode == "clean":
                if not wt.get("is_clean"):
                    reasons.append("check no_dirty_git (clean) failed: repository worktree has uncommitted changes")
            else:
                wt_root = wt.get("worktree_root") or (str(Path(project_path).resolve()) if project_path is not None else None)
                if isinstance(baselines_by_root, dict) and baselines_by_root:
                    eff_fp = baselines_by_root.get(wt_root) if wt_root else None
                else:
                    eff_fp = claimed_fingerprint
                if eff_fp is None:
                    reasons.append(
                        "check no_dirty_git (unchanged) failed: missing baseline worktree fingerprint from claim "
                        "for this worktree; claim the step with --project-path"
                    )
                elif wt.get("fingerprint") != eff_fp:
                    reasons.append("check no_dirty_git (unchanged) failed: repository worktree changed during read-only step")
        elif kind == "artifacts_required":
            need_count = check.get("count", 1)
            art_list = report.get("artifacts")
            actual_count = len(art_list) if isinstance(art_list, list) else 0
            if actual_count < need_count:
                reasons.append(
                    "check artifacts_required failed: report.artifacts needs at least %d sealed artifact URI(s) (got %d)"
                    % (need_count, actual_count)
                )
        elif kind == "findings_grounded":
            path = check.get("path") or "findings"
            if (preflight_matches_root and path in (preflight_io.get("findings_grounded") or {})
                    and preflight_io.get("data") == data
                    and preflight_io.get("findings_rev") == findings_rev):
                reasons.extend(preflight_io["findings_grounded"][path])
            else:
                found, val = _lookup_dotted(data, path)
                if not found:
                    reasons.append(f"check findings_grounded failed: missing data.{path}")
                else:
                    reasons.extend(scenario_findings.verify_findings_grounded_io(
                        val, project_path, path_label=path, rev=findings_rev
                    ))
    return reasons


def _stored_report(report, author):
    """Build the result seen by both admission checks and subsequent steps."""
    stored = dict(status=report["status"], summary=report.get("summary") or "", data=report.get("data") or {},
                  files=report.get("files") or [], evidence=report.get("evidence") or [], agent=author.agent, chat=author.by)
    if report.get("artifacts"):
        stored["artifacts"] = list(report["artifacts"])
    code = report.get("exit_code")
    if code is None:
        code = stored["data"].get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool) and -255 <= code <= 65535:
        stored["exit_code"] = code
    return stored


def _report_preview(report, step, step_rows, definition, ctx):
    """Project the proposed result using the same matrix aggregation as the scheduler."""
    proposed = dict(step, status="done", result_json=json.dumps(report, ensure_ascii=False))
    rows = [proposed if row["step_key"] == step["step_key"] else row for row in step_rows]
    entries = dict(ctx["run"]["block_context"])
    preview = dict(ctx, steps=_build_steps_context(rows, definition), run=dict(ctx["run"], block_context=entries))
    return rows, preview


def _measurement_instruction_errors(source, rows, run, definition, preview, report, previous):
    """Check the next instruction while the submitting agent can still revise its report."""
    measurements = measurement_steps(definition)
    if not measurements:
        return []
    by_id = _step_by_id_map(definition)
    entries = preview["run"]["block_context"]
    for row in rows:
        if row["status"] != "pending" or row["type"] != "instruction":
            continue
        target = by_id[row["step_id"]]
        try:
            template = templating.parse_template(instruction_text(target, run, definition))
            paths = template.paths()
            if not any(measurement_reference(path, measurements) for path in paths):
                continue
            # A dependency may only order the steps. Wait for the values used
            # by this instruction, including ancestors read through another step.
            controls = scenario_compose.admission_paths(target, by_id, entries)
            if any(path.root in ("agent", "now", "project") for path in controls + paths):
                if not all(_dependency_satisfied(dep, rows, by_id) for dep in target["needs"]):
                    continue
            inputs = {path.parts[1] for path in paths if path.root == "steps"}
            if source not in inputs:
                continue
            inputs.update(path.parts[1] for path in controls if path.root == "steps")
            pending = {dep for dep in inputs if not _dependency_satisfied(dep, rows, by_id)}
            if any(path.root == "steps" and path.parts[1] in pending for path in controls):
                continue
            if not scenario_compose.step_enabled(target, by_id, rows, preview, entries):
                continue
            if pending:
                template = known_instruction(template, measurements, pending, preview["steps"])
            for matrix in scenario_format.expand_matrix(target, preview) or [{}]:
                values = dict(preview, matrix=matrix)
                try:
                    templating.render(template, values)
                except templating.RenderTooLong:
                    # Previously accepted siblings cannot be shortened. An empty
                    # batch may also settle the position of a sibling's first row.
                    empty = (report.get("data") or {}).get("measurements") == []
                    steps = preview["steps"] if empty else previous
                    fixed = known_instruction(template, measurements, {source}, steps)
                    try:
                        templating.render(fixed, dict(values, steps=steps))
                    except templating.RenderTooLong:
                        continue
                    raise
        except templating.RenderTooLong as exc:
            return [f"Step {target['id']} cannot include data.measurements ({exc}). "
                    "Keep raw data in the artifact and resubmit a shorter report."]
        except ValueError:
            # Unresolved inputs and other template errors belong to the downstream step.
            continue
    return []


def report_step(conn, api, database, run_id, step_key, report, *, checked_project=None, project_path=None,
                author=None, expected_revision=None, preflight_io=None, runtime_io=None, now_override=None):
    """Validate and record an agent's report for a claimed step."""
    require_scenario_schema(conn, api)
    author = author or rules.current_author()
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)
    run_row = _load_run(conn, run_id, api)
    _check_run_project(run_row, checked_project, api)
    _check_expected_revision(run_row, expected_revision, api)
    if run_row["status"] in ("paused", "cancelled", "done", "failed"):
        raise _failure(api, "Run %s is %s and cannot accept reports" % (run_id, run_row["status"]), "invalid_state")
    definition = json.loads(run_row["definition_json"])
    by_def = _step_by_id_map(definition)
    step_rows = _load_steps(conn, run_id)
    # R2-J05: expire stale leases before accepting/rejecting a report.
    if _expire_leases(conn, run_row, step_rows, at_dt, at_iso):
        step_rows = _load_steps(conn, run_id)
    step = next((row for row in step_rows if row["step_key"] == step_key), None)
    if step is None:
        raise api.NotFoundError("Unknown step %s in run %s" % (step_key, run_id))
    if step["status"] != "claimed":
        raise _failure(api, "Step %s is %s; claim it first with scenario next --claim" % (step_key, step["status"]), "invalid_state")
    if step["claimed_by_chat"] != author.by:
        raise _failure(api, "Step %s is claimed by another chat (%s)" % (step_key, step["claimed_by_chat"] or "anonymous"), "conflict")

    if isinstance(report, dict):
        report = dict(report)
    spec = by_def[step["step_id"]]
    ctx = _context(run_row, step_rows, definition, project_path=project_path, agent=author.agent, now_dt=at_dt)
    baselines_by_root = _decode_baseline_fingerprints(step.get("baseline_fingerprints_json"))
    claimed_fp = _latest_claimed_fingerprint(conn, run_id, step_key) if (_step_has_check(spec, "no_dirty_git") and not baselines_by_root) else None
    findings_rev = _eval_findings_rev(conn, run_id) if _step_has_check(spec, "findings_grounded") else None
    reasons = _validate_report(
        report, step, spec, ctx, project_path, preflight_io=preflight_io,
        claimed_fingerprint=claimed_fp, findings_rev=findings_rev,
        conn=conn, run_row=run_row, baselines_by_root=baselines_by_root,
    )
    stored = None if reasons else _stored_report(report, author)
    if stored and stored["status"] == "done" and (
        measurement_steps(definition) or any(s["params"].get("evidence_from") == spec["id"]
                                            for s in definition["steps"] if s["type"] == "memory.record")
    ):
        rows, preview = _report_preview(stored, step, step_rows, definition, ctx)
        reasons.extend(scenario_artifacts.recorded_source_errors(
            conn, stored, definition, spec, run_row, ctx["steps"][spec["id"]],
            api=api, ctx=preview, run_meta=decode_run_meta(run_row)))
        if not reasons:
            reasons.extend(_measurement_instruction_errors(
                spec["id"], rows, run_row, definition, preview, stored, ctx["steps"]))
    if reasons:
        lease_until = _format_iso(at_dt + timedelta(seconds=LEASE_SECONDS))
        conn.execute(
            "UPDATE scenario_steps SET rejections = rejections + 1, lease_until = ? WHERE run_id = ? AND step_key = ?",
            (lease_until, run_id, step_key),
        )
        conn.execute("UPDATE scenario_runs SET updated_at = ?, revision = revision + 1 WHERE id = ?", (at_iso, run_id))
        _record_event(conn, at_iso, run_row["scenario_id"], run_id, step_key,
                      "report_rejected", author.by, author.agent, {"reasons": reasons})
        return {"status": "rejected", "run_id": run_id, "step_key": step_key,
                "step_status": "claimed", "lease_until": lease_until, "reasons": reasons}

    new_step_status = stored["status"]
    _adopt_unowned_run_if_needed(conn, run_row, author.by, author.agent, pre_steps=step_rows)
    conn.execute(
        "UPDATE scenario_steps SET status = ?, claimed_by_chat = NULL, claimed_by_agent = NULL, lease_until = NULL, "
        "stop_continuations = 0, result_json = ?, reason = ?, finished_at = ? WHERE run_id = ? AND step_key = ?",
        (new_step_status, json.dumps(stored, ensure_ascii=False, separators=(",", ":")),
         report.get("reason") if new_step_status == "failed" else None, at_iso, run_id, step_key),
    )
    event_detail = {"summary": stored["summary"][:300]}
    if new_step_status == "failed" and report.get("reason"):
        event_detail["reason"] = str(report["reason"])[:500]
    if "exit_code" in stored:
        event_detail["exit_code"] = stored["exit_code"]
    _record_event(conn, at_iso, run_row["scenario_id"], run_id, step_key,
                  "report_accepted" if new_step_status == "done" else "step_failed",
                  author.by, author.agent, event_detail)

    run_row, step_rows, task_milestone = _advance(conn, api, database, run_id, project_path=project_path,
                                                  agent=author.agent, now_override=at_dt, force_bump=True,
                                                  runtime_io=runtime_io)
    if task_milestone:
        scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)
    return {"status": "accepted", "run_id": run_id, "step_key": step_key,
            "step_status": new_step_status, "run_status": run_row["status"]}


def answer_step(conn, api, database, run_id, step_key, value, *, comment=None, checked_project=None,
                project_path=None, author=None, expected_revision=None, runtime_io=None, now_override=None):
    """Record the human's answer to a waiting gate or checklist step (always from the chat)."""
    require_scenario_schema(conn, api)
    _no_nul(value, "answer value", api, limit=4000)
    _no_nul(comment, "comment", api, limit=4000)
    author = author or rules.current_author()
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)
    run_row = _load_run(conn, run_id, api)
    _check_run_project(run_row, checked_project, api)
    _check_expected_revision(run_row, expected_revision, api)
    if run_row["status"] in ("paused", "cancelled", "done", "failed"):
        raise _failure(api, "Run %s is %s and cannot accept answers" % (run_id, run_row["status"]), "invalid_state")
    definition = json.loads(run_row["definition_json"])
    by_def = _step_by_id_map(definition)
    step_rows = _load_steps(conn, run_id)
    if _expire_leases(conn, run_row, step_rows, at_dt, at_iso):
        step_rows = _load_steps(conn, run_id)
    step = next((row for row in step_rows if row["step_key"] == step_key), None)
    if step is None:
        raise api.NotFoundError("Unknown step %s in run %s" % (step_key, run_id))
    if step["status"] != "waiting_human":
        raise _failure(api, "Step %s is %s, not waiting for a human answer" % (step_key, step["status"]), "invalid_state")

    spec = by_def[step["step_id"]]
    params = spec.get("params") or {}
    if spec["type"] == "gate":
        if not value.strip():
            raise _failure(api, "Gate answer must be nonempty text", "invalid_answer")
        options = params.get("options")
        if options and value not in options:
            raise _failure(api, "Answer must be one of: " + ", ".join(options), "invalid_answer")
        if params.get("allow_comment") is False and comment:
            raise _failure(api, "This gate does not allow comments", "invalid_answer")
        stored = {"status": "done", "answer": value, "comment": comment or "",
                  "summary": value + (": " + comment if comment else ""),
                  "agent": author.agent, "chat": author.by}
    else:
        ctx = _context(run_row, step_rows, definition, project_path=project_path, agent=author.agent, now_dt=at_dt)
        step_ctx = dict(ctx)
        if step["matrix_json"]:
            step_ctx["matrix"] = json.loads(step["matrix_json"])
        checked = _parse_checklist_answer(value, params["items"], step_ctx, api)
        stored = {"status": "done", "checked": checked,
                  "summary": "checked %d/%d" % (len(checked), len(params["items"])),
                  "agent": author.agent, "chat": author.by}

    _adopt_unowned_run_if_needed(conn, run_row, author.by, author.agent, pre_steps=step_rows)
    conn.execute(
        "UPDATE scenario_steps SET status = 'done', result_json = ?, finished_at = ? WHERE run_id = ? AND step_key = ?",
        (json.dumps(stored, ensure_ascii=False, separators=(",", ":")), at_iso, run_id, step_key),
    )
    event_detail = {"value": value}
    if comment is not None:
        event_detail["comment"] = comment
    _record_event(conn, at_iso, run_row["scenario_id"], run_id, step_key,
                  "answered", author.by, author.agent, event_detail)

    run_row, step_rows, task_milestone = _advance(conn, api, database, run_id, project_path=project_path,
                                                  agent=author.agent, now_override=at_dt, force_bump=True,
                                                  runtime_io=runtime_io)
    if task_milestone:
        scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)
    return {"status": "answered", "run_id": run_id, "step_key": step_key, "run_status": run_row["status"]}


def _has_other_blocking_failure(step_rows, by_def, exclude_key):
    return any(
        row["step_key"] != exclude_key
        and row["status"] == "failed"
        and not by_def[row["step_id"]].get("continue_on_failure")
        for row in step_rows
    )


def skip_step(conn, api, database, run_id, step_key, reason, *, checked_project=None, project_path=None,
              author=None, expected_revision=None, runtime_io=None, now_override=None):
    require_scenario_schema(conn, api)
    _no_nul(reason, "reason", api, limit=MAX_REASON)
    if not isinstance(reason, str) or not reason.strip():
        raise _failure(api, "skip requires a nonempty --reason", "usage_error")
    author = author or rules.current_author()
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)
    run_row = _load_run(conn, run_id, api)
    _check_run_project(run_row, checked_project, api)
    _check_expected_revision(run_row, expected_revision, api)
    if run_row["status"] in ("paused", "cancelled", "done"):
        raise _failure(api, "Run %s is %s and cannot skip steps" % (run_id, run_row["status"]), "invalid_state")
    step_rows = _load_steps(conn, run_id)
    if _expire_leases(conn, run_row, step_rows, at_dt, at_iso):
        step_rows = _load_steps(conn, run_id)
    step = next((row for row in step_rows if row["step_key"] == step_key), None)
    if step is None:
        raise api.NotFoundError("Unknown step %s in run %s" % (step_key, run_id))
    if step["status"] in ("pending", "done", "skipped"):
        raise _failure(api, "Step %s is %s and cannot be skipped" % (step_key, step["status"]), "invalid_state")
    if step["status"] == "claimed" and step["claimed_by_chat"] != author.by:
        raise _failure(api, "Step %s is claimed by another chat (%s)" % (step_key, step["claimed_by_chat"] or "anonymous"), "conflict")

    definition = json.loads(run_row["definition_json"])
    by_def = _step_by_id_map(definition)
    spec = by_def[step["step_id"]]
    if step["status"] == "failed" or spec.get("continue_on_failure"):
        ancestry = scenario_format.ancestors(definition)
        for row in step_rows:
            if step["step_id"] in ancestry.get(row["step_id"], set()) and row["status"] != "pending":
                raise _failure(
                    api,
                    "Cannot skip step %s because downstream step %s is already %s"
                    % (step["step_key"], row["step_key"], row["status"]),
                    "invalid_state",
                )
    previous_status = run_row["status"]
    _adopt_unowned_run_if_needed(conn, run_row, author.by, author.agent, pre_steps=step_rows)
    begin_frozen_step_work(conn, run_row, step)
    conn.execute(
        "UPDATE scenario_steps SET status = 'skipped', claimed_by_chat = NULL, claimed_by_agent = NULL, "
        "lease_until = NULL, stop_continuations = 0, result_json = NULL, reason = ?, finished_at = ? "
        "WHERE run_id = ? AND step_key = ?",
        (reason.strip(), at_iso, run_id, step_key),
    )
    _record_event(conn, at_iso, run_row["scenario_id"], run_id, step_key,
                  "step_skipped", author.by, author.agent, {"reason": reason.strip()})
    if previous_status == "failed" and not _has_other_blocking_failure(step_rows, by_def, step_key):
        conn.execute("UPDATE scenario_runs SET status = 'running' WHERE id = ?", (run_id,))
    run_row, step_rows, task_milestone = _advance(
        conn, api, database, run_id, project_path=project_path, agent=author.agent,
        now_override=at_dt, force_bump=True, previous_status=previous_status, runtime_io=runtime_io,
    )
    if task_milestone:
        scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)
    return {"status": "skipped", "run_id": run_id, "step_key": step_key, "run_status": run_row["status"]}


def retry_step(conn, api, database, run_id, step_key=None, *, checked_project=None, project_path=None,
               author=None, expected_revision=None, runtime_io=None, now_override=None):
    """Retry a failed or blocked step, enforcing retry.max and downstream invariants (R2-J13, R3-S3, R3-C1)."""
    require_scenario_schema(conn, api)
    author = author or rules.current_author()
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)
    run_row = _load_run(conn, run_id, api)
    _check_run_project(run_row, checked_project, api)
    _check_expected_revision(run_row, expected_revision, api)
    if run_row["status"] in ("paused", "cancelled", "done"):
        raise _failure(api, "Run %s is %s and cannot be retried" % (run_id, run_row["status"]), "invalid_state")
    step_rows = _load_steps(conn, run_id)
    if _expire_leases(conn, run_row, step_rows, at_dt, at_iso):
        step_rows = _load_steps(conn, run_id)
    definition = json.loads(run_row["definition_json"])
    by_def = _step_by_id_map(definition)
    ancestry = scenario_format.ancestors(definition)
    if step_key is None:
        def _has_downstream_progress(cand):
            return any(
                cand["step_id"] in ancestry.get(other["step_id"], set()) and other["status"] != "pending"
                for other in step_rows
            )
        target = (
            next((r for r in step_rows if r["status"] == "failed" and not by_def[r["step_id"]].get("continue_on_failure") and not _has_downstream_progress(r)), None)
            or next((r for r in step_rows if r["status"] == "blocked"), None)
            or next((r for r in step_rows if r["status"] == "failed" and not _has_downstream_progress(r)), None)
            or next((r for r in step_rows if r["status"] in ("failed", "blocked")), None)
        )
        if target is None:
            raise _failure(api, "No failed or blocked step to retry in run " + run_id, "invalid_state")
    else:
        target = next((row for row in step_rows if row["step_key"] == step_key), None)
        if target is None:
            raise api.NotFoundError("Unknown step %s in run %s" % (step_key, run_id))
        if target["status"] not in ("failed", "blocked"):
            raise _failure(api, "Step %s is %s, not failed or blocked" % (step_key, target["status"]), "invalid_state")

    spec = by_def[target["step_id"]]
    # R3-S3 / R3-I9: refuse retrying a failed step once any downstream dependent has already left pending.
    if target["status"] == "failed" or spec.get("continue_on_failure"):
        for row in step_rows:
            if target["step_id"] in ancestry.get(row["step_id"], set()) and row["status"] != "pending":
                raise _failure(
                    api,
                    "Cannot retry step %s because downstream step %s is already %s"
                    % (target["step_key"], row["step_key"], row["status"]),
                    "invalid_state",
                )
    if target["status"] == "failed":
        counts = failed_retry_counts(conn, run_id, decode_run_meta(run_row), step_rows)
        used = counts.get(target["step_key"], 0)
        retry_cfg = spec.get("retry")
        if retry_cfg is not None and used >= retry_cfg["max"]:
            raise _failure(api, "Step %s reached its retry limit (%d retries)" % (
                target["step_key"], retry_cfg["max"]), "retry_limit")
        counts[target["step_key"]] = used + 1
        set_run_meta(conn, run_id, {"failed_retries": counts})

    previous_status = run_row["status"]
    begin_frozen_step_work(conn, run_row, target)
    reset_status = "pending" if target["status"] == "blocked" and target["matrix_index"] is None else "ready"
    if spec["type"] in ("gate", "checklist") and reset_status == "ready":
        reset_status = "waiting_human"
    conn.execute(
        "UPDATE scenario_steps SET status = ?, claimed_by_chat = NULL, claimed_by_agent = NULL, lease_until = NULL, "
        "baseline_fingerprints_json = '{}', stop_continuations = 0, result_json = NULL, reason = NULL, finished_at = NULL "
        "WHERE run_id = ? AND step_key = ?",
        (reset_status, run_id, target["step_key"]),
    )
    _revert_unowned_run_if_unclaimed(conn, run_row)
    if previous_status == "failed" and not _has_other_blocking_failure(step_rows, by_def, target["step_key"]):
        conn.execute("UPDATE scenario_runs SET status = 'running' WHERE id = ?", (run_id,))
    _record_event(conn, at_iso, run_row["scenario_id"], run_id, target["step_key"],
                  "retried", author.by, author.agent, {})
    run_row, step_rows, task_milestone = _advance(
        conn, api, database, run_id, project_path=project_path, agent=author.agent,
        now_override=at_dt, force_bump=True, previous_status=previous_status, runtime_io=runtime_io,
    )
    if task_milestone:
        scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)
    return {"status": "retried", "run_id": run_id, "step_key": target["step_key"], "run_status": run_row["status"]}


def set_run_state(conn, api, database, run_id, action, *, checked_project=None, project_path=None,
                  author=None, expected_revision=None, runtime_io=None, now_override=None):
    """pause, resume or cancel a run."""
    require_scenario_schema(conn, api)
    author = author or rules.current_author()
    at_dt = _now_dt(api, now_override)
    at_iso = _format_iso(at_dt)
    run_row = _load_run(conn, run_id, api)
    _check_run_project(run_row, checked_project, api)
    _check_expected_revision(run_row, expected_revision, api)
    definition = json.loads(run_row["definition_json"])

    if action == "pause":
        if run_row["status"] not in ("running", "waiting"):
            raise _failure(api, "Cannot pause run in status " + run_row["status"], "invalid_state")
        conn.execute("UPDATE scenario_runs SET status = 'paused', updated_at = ?, revision = revision + 1 WHERE id = ?",
                     (at_iso, run_id))
        _record_event(conn, at_iso, run_row["scenario_id"], run_id, None, "paused", author.by, author.agent, {})
    elif action == "resume":
        if run_row["status"] != "paused":
            raise _failure(api, "Cannot resume run in status " + run_row["status"], "invalid_state")
        conn.execute("UPDATE scenario_runs SET status = 'running', updated_at = ? WHERE id = ?", (at_iso, run_id))
        _record_event(conn, at_iso, run_row["scenario_id"], run_id, None, "resumed", author.by, author.agent, {})
        run_row, step_rows, _ = _advance(conn, api, database, run_id, project_path=project_path,
                                         agent=author.agent, now_override=at_dt,
                                         force_bump=True, previous_status="paused", runtime_io=runtime_io)
        scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)
        is_base = get_baseline_run_id(conn, run_row["scenario_id"], run_row["project_id"]) == run_id
        return _format_status(run_row, step_rows, definition, view="scenario-run",
                              is_baseline=is_base, run_meta=get_run_meta(conn, run_id))
    elif action == "cancel":
        if run_row["status"] in ("done", "cancelled"):
            raise _failure(api, "Run %s is already %s" % (run_id, run_row["status"]), "invalid_state")
        conn.execute("UPDATE scenario_runs SET status = 'cancelled', updated_at = ?, revision = revision + 1 WHERE id = ?",
                     (at_iso, run_id))
        _release_all_claims(conn, run_id)
        _record_event(conn, at_iso, run_row["scenario_id"], run_id, None, "cancelled", author.by, author.agent, {})
    else:
        raise ValueError("unknown action " + action)

    run_row = _load_run(conn, run_id, api)
    step_rows = _load_steps(conn, run_id)
    scenario_tasks.sync_run_task(conn, api, run_row, step_rows, definition)
    is_base = get_baseline_run_id(conn, run_row["scenario_id"], run_row["project_id"]) == run_id
    return _format_status(run_row, step_rows, definition, view="scenario-run",
                          is_baseline=is_base, run_meta=get_run_meta(conn, run_id))


def _format_status(run_row, step_rows, definition, *, view="scenario-status", is_baseline=False, run_meta=None):
    by_def = _step_by_id_map(definition) if isinstance(definition, dict) and definition.get("steps") else {}
    steps = []
    for row in step_rows:
        spec = by_def.get(row["step_id"]) or {}
        item = {
            "key": row["step_key"],
            "id": row["step_id"],
            "type": row["type"],
            "status": row["status"],
            "executor": {"role": row["executor_role"], "agent": row["executor_agent"]},
            "attempts": row["attempts"],
            "rejections": row["rejections"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }
        if spec.get("_block_parent"):
            item["block_parent"] = spec["_block_parent"]
        if spec.get("_block_source"):
            item["block_source"] = spec["_block_source"]
        if row["matrix_json"]:
            item["matrix"] = json.loads(row["matrix_json"])
        if row["claimed_by_chat"] is not None or row["status"] == "claimed":
            item["claimed_by_chat"] = row["claimed_by_chat"]
            item["lease_until"] = row["lease_until"]
        if row["reason"]:
            item["reason"] = row["reason"]
        if row["result_json"]:
            parsed = json.loads(row["result_json"])
            item["summary"] = parsed.get("summary", "")
            if "answer" in parsed:
                item["answer"] = parsed["answer"]
            if parsed.get("artifacts"):
                item["artifacts"] = parsed["artifacts"]
        steps.append(item)
    meta = decode_run_meta(run_row) if run_meta is None else (run_meta if isinstance(run_meta, dict) else {})
    out = {
        "view": view,
        "run_id": run_row["id"],
        "scenario_id": run_row["scenario_id"],
        "scenario_version": run_row["scenario_version"],
        "scope": run_row["scope"],
        "project_id": run_row["project_id"],
        "status": run_row["status"],
        "run_kind": run_row["run_kind"] or meta.get("kind", "prod"),
        "is_baseline": bool(is_baseline),
        "task_entry_id": run_row["task_entry_id"],
        "inputs": json.loads(run_row["inputs_json"]),
        "created_by_chat": run_row["created_by_chat"],
        "created_by_agent": run_row["created_by_agent"],
        "created_at": run_row["created_at"],
        "updated_at": run_row["updated_at"],
        "revision": run_row["revision"],
        "steps": steps,
    }
    if run_row["user_task_id"] is not None:
        out["user_task_id"] = run_row["user_task_id"]
    for meta_key in ("parent_run_id", "fork_from", "case_id", "memory_mode", "current_fp", "base_rev", "head_rev"):
        if meta.get(meta_key) is not None:
            out[meta_key] = meta[meta_key]
    return out


def step_result(conn, api, run_id, step_key, *, checked_project=None):
    """Read the recorded output of one attempt without reloading current knowledge."""
    require_scenario_schema(conn, api)
    run = _load_run(conn, run_id, api)
    _check_run_project(run, checked_project, api)
    row = conn.execute(
        "SELECT attempts, status, result_json, matrix_json FROM scenario_steps WHERE run_id = ? AND step_key = ?",
        (run_id, step_key)).fetchone()
    if row is None:
        raise api.NotFoundError("Unknown run step")
    attempts, status, result_json, matrix_json = row
    result = json.loads(result_json) if result_json else {}
    fields = ("summary", "files", "evidence", "exit_code", "agent", "chat")
    output = {key: result[key] for key in fields if key in result}
    if matrix_json:
        output["matrix"] = json.loads(matrix_json)
    return {**output, "view": "scenario-step-result", "run_id": run_id, "step_key": step_key, "status": status,
            "attempts": attempts, "data": result.get("data", {}), "artifacts": result.get("artifacts", [])}


def run_status(conn, api, run_id, *, checked_project=None, include_findings=False):
    require_scenario_schema(conn, api)
    run_row = _load_run(conn, run_id, api)
    _check_run_project(run_row, checked_project, api)
    step_rows = _load_steps(conn, run_id)
    definition = json.loads(run_row["definition_json"])
    is_base = get_baseline_run_id(conn, run_row["scenario_id"], run_row["project_id"]) == run_id
    out = _format_status(run_row, step_rows, definition, is_baseline=is_base)
    if include_findings:
        deduped, _ = scenario_findings._extract_run_findings(definition, step_rows)
        rem_map = scenario_findings.remediated_files_by_step(definition, step_rows)
        fb_map = scenario_findings.parse_feedback_json(run_row.get("feedback_json"))
        enriched = []
        for f in deduped:
            fb = fb_map.get(f["finding_id"]) or {}
            item = {
                "finding_id": f["finding_id"],
                "file": f["file"],
                "line": f["line"],
                "severity": f["severity"],
                "title": f["title"],
                "status": f["status"],
                "step_id": f.get("step_id"),
                "source_steps": list(f.get("source_steps") or ()),
                "corroborated_by": list(f.get("corroborated_by") or ()),
                "consensus_ratio": f.get("consensus_ratio"),
                "verdict": fb.get("verdict"),
                "resolution": fb.get("resolution") or scenario_findings.default_finding_resolution(f, rem_map),
            }
            if f.get("end_line") is not None:
                item["end_line"] = f["end_line"]
            if fb.get("note"):
                item["note"] = fb["note"]
            if fb.get("pattern_entry_id"):
                item["pattern_entry_id"] = fb["pattern_entry_id"]
            enriched.append(item)
        out["findings"] = enriched
    return out


def list_runs(conn, api, *, active=False, chat=None, project_id=None, scenario_id=None,
              task_id=None, unlinked=False, limit=20, now_override=None):
    require_scenario_schema(conn, api)
    if project_id is not None:
        api.require_project(conn, project_id)
    if task_id is not None and unlinked:
        raise _failure(api, "Cannot combine --task and --unlinked", "usage_error")
    clauses, params = [], []
    if active:
        clauses.append("r.status IN ('running', 'waiting', 'paused')")
    if chat is not None:
        clauses.append("(r.created_by_chat = ? OR r.id IN (SELECT run_id FROM scenario_steps WHERE claimed_by_chat = ?))")
        params.extend([chat, chat])
    if project_id is not None:
        clauses.append("r.project_id = ?")
        params.append(project_id)
    if scenario_id is not None:
        clauses.append("r.scenario_id = ?")
        params.append(scenario_id)
    if task_id is not None:
        clean_tid = scenario_tasks._clean_identifier(api, task_id, "task_id")
        clauses.append("r.user_task_id = ?")
        params.append(clean_tid)
    elif unlinked:
        clauses.append("r.user_task_id IS NULL AND r.run_kind <> 'eval'")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    fetch_limit = max(limit * 3, 60) if chat is not None else limit
    raw_rows = conn.execute(
        "SELECT r.id, r.scenario_id, r.scope, r.project_id, r.scenario_version, r.status, r.task_entry_id, r.user_task_id, "
        "r.created_by_chat, r.created_by_agent, r.created_at, r.updated_at, r.revision, r.run_kind, r.origin_unowned "
        "FROM scenario_runs r"
        + where + " ORDER BY r.updated_at DESC, r.id DESC LIMIT ?",
        params + [fetch_limit],
    ).fetchall()

    if chat is not None and raw_rows:
        now_dt = _now_dt(api, now_override)
        cand_ids = [r["id"] for r in raw_rows]
        placeholders = ",".join("?" for _ in cand_ids)
        steps_by_run = {rid: [] for rid in cand_ids}
        for srow in conn.execute(
            f"SELECT run_id, step_key, status, executor_role, claimed_by_chat, lease_until, reason, result_json "
            f"FROM scenario_steps WHERE run_id IN ({placeholders})",
            cand_ids,
        ).fetchall():
            steps_by_run[srow["run_id"]].append(dict(srow))

        def _is_live_claim(s):
            if s["status"] != "claimed":
                return False
            if s.get("lease_until"):
                try:
                    return _parse_iso(s["lease_until"]) > now_dt
                except (ValueError, TypeError):
                    return True
            return True

        filtered = []
        for r in raw_rows:
            rd = dict(r)
            rsteps = steps_by_run.get(rd["id"]) or ()
            has_my_live_claim = any(_is_live_claim(s) and s.get("claimed_by_chat") == chat for s in rsteps)
            owner = rd.get("created_by_chat")
            if rd.get("origin_unowned") and owner is not None:
                has_owner_live_claim = any(_is_live_claim(s) and s.get("claimed_by_chat") == owner for s in rsteps)
                if not has_owner_live_claim and not _has_interactive_completed_steps(
                    rsteps, conn=conn, run_id=rd["id"], owner_chat=owner
                ):
                    rd["created_by_chat"] = None
                    rd["created_by_agent"] = None
                    owner = None
            if owner == chat or has_my_live_claim:
                filtered.append(rd)
                if len(filtered) >= limit:
                    break
        rows = filtered
    else:
        rows = [dict(r) for r in raw_rows[:limit]]

    baselines = {
        bid
        for sid, pid in {(row["scenario_id"], row["project_id"]) for row in rows}
        for bid in (get_baseline_run_id(conn, sid, pid),)
        if bid
    }
    return {
        "view": "scenario-runs",
        "runs": [
            {
                "run_id": row["id"],
                **{k: row[k] for k in row.keys() if k not in ("id", "origin_unowned")},
                "is_baseline": row["id"] in baselines,
                "run_kind": row["run_kind"] or "prod",
            }
            for row in rows
        ],
    }
