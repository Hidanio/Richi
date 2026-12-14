"""Phase 3 scenario workflows: DAG fork (pin data), trust-bound Git export/import, and CLI Golden Eval.

* `fork_run`: creates an isolated `run_kind='fork'` run copying compatible terminal non-descendant steps
  strictly by DAG `needs` and recomputing `from_step`, its descendants, and any non-terminal/changed siblings.
* `export_scenario` / `import_scenario`: portable JSON export/import with Security Summary (including
  `instruction` steps) and SHA-256 trust bound to `(scope, project_id, sha256)` (never blind `--trust`).
* `golden_*` / `eval_start` / `eval_score`: fixed-commit (hex SHA) golden bug benchmarks with memory
  isolation modes (`clean | as_of_commit | with_fp_only`), 1-to-1 severity-agnostic matching, `extra_unjudged`,
  and Paired Bug Diff.
"""
from datetime import datetime, timezone
import json
import re

from . import rules, scenario_compose, scenario_findings, scenario_format, scenario_registry, scenario_review, scenario_runs, scenarios, templating


TRUST_PREFIX = "scenario-trust:"
TRUST_V2_PREFIX = "scenario-trust-v2:"
GOLDEN_PREFIX = "scenario-golden:"
MEMORY_MODES = ("clean", "as_of_commit", "with_fp_only")
MAX_GOLDEN_ITEMS = 50
MAX_GOLDEN_BYTES = 64 * 1024
_LINE_SLOP = 5
_COMMIT_SHA = re.compile(r"^[0-9a-fA-F]{7,64}\Z")


def _resolve_safe(conn, api, scenario_id, project_id, *, scope=None):
    try:
        return scenarios.resolve(conn, scenario_id, project_id, scope=scope)
    except scenario_format.UnsupportedVersion as exc:
        raise scenario_runs._failure(api, str(exc), "unsupported_scenario") from exc
    except ValueError as exc:
        raise scenario_runs._failure(api, str(exc), "invalid_scenario") from exc


def _check_project_binding(target_project, checked_project, api, subject):
    if checked_project is not None and target_project is not None and target_project != checked_project:
        raise scenario_runs._failure(
            api,
            f"{subject} belongs to project '{target_project}', but --project-path is bound to '{checked_project}'",
            "project_mismatch",
        )


# ---------------------------------------------------------------- 1. Fork (Pin Data)


def _step_rows_terminal(step_spec, rows):
    if not rows:
        return False
    allow_failed = bool(step_spec.get("continue_on_failure"))
    for r in rows:
        if r["status"] in ("done", "skipped"):
            continue
        if r["status"] == "failed" and allow_failed:
            continue
        return False
    return True


def _step_shape_compatible(step_spec, rows):
    if not rows:
        return False
    if any(r["type"] != step_spec["type"] for r in rows):
        return False
    want_matrix = "matrix" in step_spec
    has_matrix = any(r["matrix_index"] is not None for r in rows)
    if want_matrix and not has_matrix:
        # A conditional matrix step whose `if` evaluated false before expansion stays a single skipped row.
        return len(rows) == 1 and rows[0]["status"] == "skipped" and rows[0]["matrix_index"] is None
    return want_matrix == has_matrix


def _frozen_outputs_compatible(spec, rows):
    outputs = spec.get("outputs")
    if not outputs:
        return True
    for row in rows:
        if row["status"] == "done":
            report = json.loads(row["result_json"] or "{}")
            if scenario_format.output_contract_errors(outputs, report.get("data") or {}, report.get("files") or []):
                return False
    return True


def _approval_contract(step, context):
    """The question or indexed checklist the human sees, including its answer rules."""
    def render(text):
        template = templating.parse_template(text)
        if any(path.root not in ("inputs", "steps", "matrix") for path in template.paths()):
            # The original display context (e.g. the active agent or wall clock) was not recorded.
            raise ValueError("unrecorded approval context")
        return templating.render(template, context)

    params = step["params"]
    title = render(step.get("title") or step["id"])
    if step["type"] == "gate":
        return title, render(params["question"]), params.get("options", []), params.get("allow_comment", True)
    return title, [(render(item["text"]), item.get("required", False)) for item in params["items"]]


def _admission_conditions(step, context):
    conditions = []
    enabled = True
    while step:
        guard = step.get("if")
        if guard:
            condition = templating.parse_condition(guard)
            if any(path.root not in ("inputs", "steps") for path in condition.paths()):
                raise ValueError("unrecorded condition context")
            passed = templating.evaluate(condition, context)
            conditions.append((step["id"], guard, passed))
            enabled = enabled and passed
        if "_block_steps" in step:
            conditions.append((step["id"], step.get("_block_inputs", {}), _execution_contract(step, context)))
        step = context["definitions"].get(step.get("_block_parent"))
    return conditions, enabled


def _execution_contract(step, context):
    """Bind the same parameter and check templates the scenario format validates."""
    params = dict(step.get("params", {}))
    if step["type"] in ("instruction", "storage"):
        params["text"] = scenario_runs.instruction_text(step, context["run_row"], context["definition"])
    checks = step.get("checks", [])
    fields = []
    scenario_format._params(dict(step, params=params), "", fields)
    scenario_format._checks(checks, ".checks", step, fields)
    bound = {}
    for location, kind, parsed in fields:
        for path in parsed.paths():
            if path.root not in ("inputs", "steps", "matrix"):
                raise ValueError("unrecorded execution context")
            if path.root == "inputs" and context["definition"]["inputs"][path.parts[1]]["type"] == "secret":
                raise ValueError("runtime-only input")
        if kind == "condition":
            bound[location] = templating.evaluate(parsed, context)
        elif kind == "scenario_input":
            bound[location] = templating.value(parsed, context)
        else:
            try:
                bound[location] = templating.render(parsed, context)
            except templating.RenderTooLong:
                if step["type"] != "instruction" or location != ".params.text":
                    raise
                # The read command identifies the source, but different filters may use the same command.
                ctx = dict(context, run={"id": context["run_row"]["id"]})
                rendered = scenario_runs.render_instruction(parsed.source, ctx, context["definition"])
                bound[location] = (parsed.source, rendered)

    def effective(value, location):
        if location in bound:
            return bound[location]
        if isinstance(value, dict):
            return {k: effective(v, location + "." + k) for k, v in value.items()}
        if isinstance(value, list):
            return [effective(v, "%s[%d]" % (location, i)) for i, v in enumerate(value)]
        return value

    return scenario_format.canonical_json(effective({"params": params, "checks": checks}, ""))


def _frozen_contract_error(spec, original, rows, contexts):
    if not _frozen_outputs_compatible(spec, rows):
        return "its result does not satisfy the latest outputs"
    if contexts is None or not rows or not original or not _step_shape_compatible(spec, rows):
        return None
    if spec.get("checks", []) != original.get("checks", []):
        return "its report checks changed"
    old_ctx, new_ctx = contexts
    try:
        old_conditions, enabled = _admission_conditions(original, old_ctx)
        new_conditions, _ = _admission_conditions(spec, new_ctx)
    except ValueError:
        return "its execution conditions cannot be verified from frozen data"
    if old_conditions != new_conditions or set(spec["needs"]) != set(original["needs"]):
        return "its execution conditions changed"
    if (scenario_format.executor(spec) != scenario_format.executor(original)
            or any(spec.get(k) != original.get(k) for k in ("hints", "retry", "continue_on_failure", "matrix_mode"))):
        return "its execution settings changed"
    if "matrix" in spec and any(row["matrix_index"] is not None for row in rows):
        try:
            expected = scenario_format.expand_matrix(spec, new_ctx)
            actual = [(row["matrix_index"], json.loads(row["matrix_json"])) for row in rows]
            if actual != list(enumerate(expected)):
                return "its frozen instances do not match the latest matrix"
        except (ValueError, TypeError):
            return "its latest matrix cannot be established from the frozen inputs and reports"
    compare = _approval_contract if spec["type"] in ("gate", "checklist") else _execution_contract
    for row in rows:
        if row["status"] == "skipped" and not enabled:
            continue
        matrix = json.loads(row["matrix_json"] or "{}")
        try:
            previous = compare(original, dict(old_ctx, matrix=matrix))
            latest = compare(spec, dict(new_ctx, matrix=matrix))
        except ValueError:
            return "its original and latest work cannot be verified from frozen data"
        if previous != latest:
            return "its work or answer rules changed"
    return None


def _block_finalizer_changed(step_spec, src_spec):
    """Return True when a compiled `type: 'scenario'` finalizer's inner steps or terminal sinks changed."""
    if step_spec.get("type") != "scenario":
        return False
    if not isinstance(src_spec, dict) or src_spec.get("type") != "scenario":
        return True
    return (
        list(src_spec.get("_block_steps") or ()) != list(step_spec.get("_block_steps") or ())
        or list(src_spec.get("needs") or ()) != list(step_spec.get("needs") or ())
    )


def fork_partition(definition, src_def, src_steps, source_run, from_step_id, api, *, fork_inputs=None):
    """Select frozen source rows and the steps to rerun for both preflight and execution."""
    source_run_id = source_run["id"]
    by_def = {s["id"]: s for s in definition["steps"]}
    if from_step_id not in by_def:
        raise api.NotFoundError(f"Unknown step '{from_step_id}' in scenario {definition['id']}")
    ancestry = scenario_format.ancestors(definition)
    src_by_step_id = {}
    for row in src_steps:
        src_by_step_id.setdefault(row["step_id"], []).append(row)

    # A compiled block finalizes after its children. The children belong to the fork
    # even though they are DAG ancestors of the finalizer, including nested blocks.
    owned = {from_step_id} | scenario_compose.transitive_block_steps(by_def, from_step_id)
    src_by_def = {s["id"]: s for s in src_def["steps"]}
    contexts = None
    if fork_inputs is not None:
        old_inputs, new_inputs, latest_scope = fork_inputs
        src_skips = tuple(scenario_runs.decode_run_meta(source_run).get("manual_skips") or ())
        contexts = (
            {"inputs": old_inputs, "definition": src_def, "definitions": src_by_def, "run_row": source_run,
             "steps": scenario_runs._build_steps_context(src_steps, src_def, manual_skips=src_skips)},
            {"inputs": new_inputs, "definition": definition, "definitions": by_def, "run_row": dict(source_run, scope=latest_scope),
             "steps": scenario_runs._build_steps_context(src_steps, definition, manual_skips=src_skips)},
        )
    incompatible = {}
    for sid, spec in by_def.items():
        reason = _frozen_contract_error(spec, src_by_def.get(sid), src_by_step_id.get(sid, ()), contexts)
        if reason:
            incompatible[sid] = reason
    prerequisites = ancestry[from_step_id] - owned
    if prerequisites and source_run["run_kind"] == "eval":
        validate_stored_eval_inputs(source_run, src_def, scenario_runs.decode_run_meta(source_run), api)
    for anc_id in sorted(prerequisites):
        anc_rows = src_by_step_id.get(anc_id) or []
        anc_spec = by_def[anc_id]
        if not anc_rows:
            raise scenario_runs._failure(
                api, f"Cannot fork from {from_step_id}: prerequisite step '{anc_id}' is missing in source run {source_run_id}",
                "invalid_state",
            )
        if not _step_shape_compatible(anc_spec, anc_rows):
            raise scenario_runs._failure(
                api, f"Cannot fork from {from_step_id}: prerequisite step '{anc_id}' changed type/matrix shape in latest definition",
                "invalid_state",
            )
        if not _step_rows_terminal(anc_spec, anc_rows):
            raise scenario_runs._failure(
                api, f"Cannot fork from {from_step_id}: prerequisite step '{anc_id}' is not terminal in source run",
                "invalid_state",
            )
        # A changed block finalizer is rebuilt from its validated children below.
        if anc_id in incompatible and not _block_finalizer_changed(anc_spec, src_by_def.get(anc_id)):
            raise scenario_runs._failure(
                api, f"Cannot freeze prerequisite '{anc_id}': {incompatible[anc_id]}. "
                     f"Fork from '{anc_id}' to recompute it.",
                "invalid_state",
            )

    # Determine recompute set: from_step, its descendants, plus any non-terminal / missing / shape-changed siblings
    # and their descendants — so --dry-run and actual execution agree 100% and never create zombie claimed steps!
    base_recompute = owned
    for s in definition["steps"]:
        sid = s["id"]
        rows = src_by_step_id.get(sid) or []
        if (
            not rows or sid in incompatible
            or not _step_shape_compatible(s, rows)
            or not _step_rows_terminal(s, rows)
            or _block_finalizer_changed(s, src_by_def.get(sid))
        ):
            base_recompute.add(sid)

    recompute_ids = set(base_recompute)
    for sid, anc in ancestry.items():
        if anc & base_recompute:
            recompute_ids.add(sid)

    return src_by_step_id, recompute_ids


def _legacy_target_results(run_row, definition, steps):
    meta = scenario_runs.decode_run_meta(run_row)
    affected = set(meta.get("legacy_worktree_steps", ()))
    if meta.get("legacy_worktree_result"):
        affected.add("diff_check")
    affected.update(scenario_runs.legacy_eval_worktree_steps(run_row, definition))
    return affected.intersection(row["step_id"] for row in steps if row["status"] == "done")


def build_fork_run_meta(src_row, src_meta, src_def, src_steps, definition, from_step_id, frozen_ids, *,
                        use_latest=False, source_retries=None):
    """Assemble fork run metadata identically for preflight simulation and persisted `fork_run`."""
    src_is_eval = (
        scenario_format.row_opt(src_row, "run_kind") == "eval"
        or src_meta.get("kind") == "eval"
        or src_meta.get("case_id") is not None
    )
    fork_meta = {
        "kind": "eval" if src_is_eval else "fork",
        "forked": True,
        "parent_run_id": src_row["id"],
        "fork_from": from_step_id,
        "use_latest": bool(use_latest),
    }
    if "definition_scope" in src_meta:
        fork_meta["definition_scope"] = src_meta["definition_scope"]
    frozen_set = set(frozen_ids)
    retries = source_retries or {}
    fork_meta["frozen_steps"] = list(frozen_ids)
    fork_meta["failed_retries"] = {
        skey: retries[skey]
        for row in src_steps
        for skey in (scenario_format.row_opt(row, "step_key") or scenario_format.row_opt(row, "step_id"),)
        if scenario_format.row_opt(row, "step_id") in frozen_set and skey in retries
    }
    fork_meta["block_entries"] = scenario_compose.inherited_entries(src_meta, definition, src_def, frozen_ids)
    src_manual_set = set(src_meta.get("manual_skips") or ())
    inherited_skips = [
        skey
        for row in src_steps
        for skey in (scenario_format.row_opt(row, "step_key") or scenario_format.row_opt(row, "step_id"),)
        if scenario_format.row_opt(row, "step_id") in frozen_set and skey in src_manual_set
    ]
    if inherited_skips:
        fork_meta["manual_skips"] = inherited_skips
    inherited_worktree_steps = _legacy_target_results(src_row, src_def, src_steps) & frozen_set
    if inherited_worktree_steps:
        fork_meta["legacy_worktree_steps"] = sorted(inherited_worktree_steps)
    for inherit_key in (
        "memory_mode", "case_id", "case_scope", "case_project_id", "commit_time", "base_rev", "head_rev", "current_fp",
    ):
        if src_meta.get(inherit_key) is not None:
            fork_meta[inherit_key] = src_meta[inherit_key]
    src_task_id = scenario_format.row_opt(src_row, "user_task_id")
    if not src_is_eval and src_task_id is not None:
        fork_meta["user_task_id"] = src_task_id
    return fork_meta


def fork_run(conn, api, database, source_run_id, from_step_id, *, use_latest=False, dry_run=False,
             checked_project=None, project_path=None, author=None, now_override=None, runtime_io=None):
    """Fork a scenario run from `from_step_id`, freezing compatible terminal non-descendant steps by DAG `needs`."""
    scenario_runs.require_scenario_schema(conn, api)
    author = author or rules.current_author()
    at_dt = scenario_runs._now_dt(api, now_override)
    at_iso = scenario_runs._format_iso(at_dt)

    src_row = scenario_runs._load_run(conn, source_run_id, api)
    scenario_runs._check_run_project(src_row, checked_project, api)
    src_steps = scenario_runs._load_steps(conn, source_run_id)
    src_def = json.loads(src_row["definition_json"])
    src_meta = scenario_runs.decode_run_meta(src_row)

    if use_latest:
        resolved = _resolve_safe(conn, api, src_row["scenario_id"], src_row["project_id"],
                                 scope=src_meta.get("definition_scope"))
        if resolved is None:
            retired = scenario_registry.RETIRED_BUILTINS.get(src_row["scenario_id"])
            suffix = (" (" + retired["hint"] + ")") if retired else ""
            raise api.NotFoundError("Cannot resolve latest definition for scenario: " + src_row["scenario_id"] + suffix)
        try:
            definition = scenarios.expand(
                conn, resolved["definition"], project_id=src_row["project_id"], parent_scope=resolved["scope"],
                eval_case=src_meta if src_row["run_kind"] == "eval" else None,
            )
        except LookupError as exc:
            raise api.NotFoundError(str(exc)) from exc
        except scenario_format.UnsupportedVersion as exc:
            raise scenario_runs._failure(api, str(exc), "unsupported_scenario") from exc
        except (scenario_format.FormatError, ValueError) as exc:
            raise scenario_runs._failure(api, str(exc), "invalid_scenario") from exc
        scn_version = int(resolved.get("version") or src_row["scenario_version"])
        target_scope = resolved["scope"]
        scn_sha256 = resolved.get("sha256") or scenario_format.digest(resolved["definition"])
    else:
        definition = src_def
        scn_version = int(src_row["scenario_version"])
        target_scope = src_row["scope"]
        scn_sha256 = src_row["scenario_sha256"] or scenario_format.digest(definition)

    if src_row["project_id"] is None and scenario_registry.requires_project(definition):
        raise scenario_runs._failure(
            api,
            f"Scenario {src_row['scenario_id']} uses project-bound checks and requires a project-scoped run",
            "invalid_input",
        )

    # Re-resolve inputs when --use-latest so new defaults are populated and missing newly required inputs fail fast
    try:
        stored_inputs = json.loads(src_row["inputs_json"] or "{}")
    except (ValueError, TypeError):
        stored_inputs = {}
    if use_latest:
        old_specs = src_def.get("inputs") or {}
        new_specs = definition.get("inputs") or {}
        cleaned_inputs = {}
        for k, v in (stored_inputs.items() if isinstance(stored_inputs, dict) else ()):
            old_is_sec = isinstance(old_specs.get(k), dict) and old_specs[k].get("type") == "secret"
            new_is_sec = isinstance(new_specs.get(k), dict) and new_specs[k].get("type") == "secret"
            # Drop inputs whose secret/non-secret classification changed so "<secret>" is never persisted as literal text.
            if old_is_sec != new_is_sec:
                continue
            cleaned_inputs[k] = v
        try:
            if src_row["run_kind"] == "eval":
                cleaned_inputs = bind_fork_eval_inputs(definition, src_meta, cleaned_inputs)
            _, redacted_inputs, missing_inputs, _ = scenarios.resolve_inputs(definition, cleaned_inputs)
        except scenario_format.FormatError as exc:
            raise scenario_runs._failure(api, str(exc), "invalid_input") from exc
        if missing_inputs:
            raise scenario_runs._failure(
                api, "Latest definition requires new input(s): " + ", ".join(missing_inputs), "missing_input"
            )
        inputs_json_str = json.dumps(redacted_inputs, ensure_ascii=False, separators=(",", ":"))
    else:
        inputs_json_str = src_row["inputs_json"]

    src_by_step_id, recompute_ids = fork_partition(
        definition, src_def, src_steps, src_row, from_step_id, api,
        fork_inputs=(stored_inputs, redacted_inputs, target_scope) if use_latest else None,
    )
    frozen_ids = [s["id"] for s in definition["steps"] if s["id"] not in recompute_ids]
    if frozen_ids and src_row["run_kind"] == "eval":
        validate_stored_eval_inputs(src_row, src_def, src_meta, api)
    recompute_ordered = [s["id"] for s in definition["steps"] if s["id"] in recompute_ids]

    if dry_run:
        return {
            "view": "scenario-fork-preview",
            "dry_run": True,
            "parent_run_id": source_run_id,
            "scenario_id": src_row["scenario_id"],
            "scenario_version": scn_version,
            "use_latest": bool(use_latest),
            "fork_from": from_step_id,
            "frozen_steps": frozen_ids,
            "recompute_steps": recompute_ordered,
        }

    cand_id = runtime_io.get("new_run_id") if isinstance(runtime_io, dict) else None
    if cand_id and conn.execute("SELECT 1 FROM scenario_runs WHERE id = ?", (cand_id,)).fetchone() is None:
        run_id = cand_id
    else:
        run_id = scenario_runs._next_run_id(conn, src_row["scenario_id"], at_dt)
    source_retries = scenario_runs.failed_retry_counts(conn, source_run_id, src_meta, src_steps)
    fork_meta = build_fork_run_meta(
        src_row, src_meta, src_def, src_steps, definition, from_step_id, frozen_ids,
        use_latest=use_latest, source_retries=source_retries,
    )
    frozen_set = set(frozen_ids)
    fork_rk, fork_parent, fork_step, fork_user_task_id, fork_meta_json = scenario_runs.split_run_meta(fork_meta)
    conn.execute(
        "INSERT INTO scenario_runs(id, scenario_id, scope, project_id, scenario_version, scenario_sha256, "
        "run_kind, parent_run_id, fork_from, origin_unowned, definition_json, inputs_json, meta_json, "
        "status, task_entry_id, user_task_id, created_by_chat, created_by_agent, created_at, updated_at, revision) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 'running', NULL, ?, ?, ?, ?, ?, 1)",
        (
            run_id, src_row["scenario_id"], target_scope, src_row["project_id"], scn_version,
            scn_sha256,
            fork_rk, fork_parent, fork_step,
            scenario_format.canonical_json(definition), inputs_json_str, fork_meta_json,
            fork_user_task_id,
            author.by, author.agent, at_iso, at_iso,
        ),
    )

    for pos, step in enumerate(definition["steps"]):
        sid = step["id"]
        if sid in frozen_set:
            for src_r in src_by_step_id[sid]:
                conn.execute(
                    "INSERT INTO scenario_steps(run_id, step_key, step_id, position, matrix_index, matrix_json, "
                    "type, executor_role, executor_agent, status, claimed_by_chat, claimed_by_agent, lease_until, "
                    "attempts, rejections, result_json, reason, started_at, finished_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id, src_r["step_key"], src_r["step_id"], pos, src_r["matrix_index"], src_r["matrix_json"],
                        src_r["type"], src_r["executor_role"], src_r["executor_agent"], src_r["status"],
                        src_r["attempts"], src_r["rejections"], src_r["result_json"], src_r["reason"],
                        src_r["started_at"], src_r["finished_at"],
                    ),
                )
        else:
            role, pinned = scenario_format.executor(step)
            conn.execute(
                "INSERT INTO scenario_steps(run_id, step_key, step_id, position, matrix_index, matrix_json, "
                "type, executor_role, executor_agent, status) VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?, 'pending')",
                (run_id, sid, sid, pos, step["type"], role, pinned),
            )

    scenario_runs._record_event(
        conn, at_iso, src_row["scenario_id"], run_id, None, "run_forked",
        author.by, author.agent,
        {"source_run_id": source_run_id, "from_step": from_step_id, "frozen": frozen_ids, "recompute": recompute_ordered},
    )
    run_row, step_rows, _ = scenario_runs._advance(
        conn, api, database, run_id, project_path=project_path, agent=author.agent,
        now_override=at_dt, runtime_io=runtime_io,
    )
    out = scenario_runs._format_status(
        run_row, step_rows, definition, view="scenario-fork", run_meta=scenario_runs.get_run_meta(conn, run_id),
    )
    out["parent_run_id"] = source_run_id
    out["fork_from"] = from_step_id
    out["frozen_steps"] = frozen_ids
    out["recompute_steps"] = recompute_ordered
    return out


# ---------------------------------------------------------------- 2. Export / Import with SHA-256 Trust


def security_summary(definition):
    """Inspect a normalized scenario definition for all agent-executable, prompt, data, and metadata surfaces."""
    commands = []
    skills = []
    instructions = []
    storage_steps = []
    memory_records = []
    memory_reads = []
    human_prompts = []
    sub_scenarios = []
    other_steps = []
    step_titles = []
    step_conditions = []
    step_matrices = []
    check_details = []
    checks = set()
    for step in definition.get("steps") or ():
        stype = step.get("type")
        params = step.get("params") or {}
        stitle = str(step.get("title") or "").strip()
        if stitle:
            step_titles.append({
                "step_id": step["id"],
                "preview": stitle[:140],
                "chars": len(stitle),
                "truncated": len(stitle) > 140,
            })
        s_if = str(step.get("if") or "").strip()
        if s_if:
            step_conditions.append({
                "step_id": step["id"],
                "kind": "if",
                "preview": s_if[:140],
                "chars": len(s_if),
                "truncated": len(s_if) > 140,
            })
        if isinstance(step.get("matrix"), dict) and step["matrix"]:
            m_keys = {}
            for mk, mv in sorted(step["matrix"].items()):
                if isinstance(mv, str):
                    m_keys[mk] = {"dynamic": mv[:140], "chars": len(mv), "truncated": len(mv) > 140}
                elif isinstance(mv, list):
                    preview = [str(x)[:80] for x in mv[:10]]
                    m_keys[mk] = {
                        "preview": preview,
                        "count": len(mv),
                        "truncated": len(mv) > 10 or any(len(str(x)) > 80 for x in mv[:10]),
                    }
            if m_keys:
                step_matrices.append({"step_id": step["id"], "keys": m_keys})
        if stype == "command":
            cmd_item = {"step_id": step["id"], "command": params.get("command", "")}
            if params.get("cwd"):
                cmd_item["cwd"] = params["cwd"]
            commands.append(cmd_item)
        elif stype == "skill":
            sk_item = {"step_id": step["id"], "skill": params.get("skill")}
            sk_inst = str(params.get("instruction") or "").strip()
            if sk_inst:
                sk_item["instruction_preview"] = sk_inst[:140]
                sk_item["instruction_chars"] = len(sk_inst)
                sk_item["instruction_truncated"] = len(sk_inst) > 140
            skills.append(sk_item)
        elif stype == "instruction":
            txt = str(params.get("text") or "").strip()
            instructions.append({
                "step_id": step["id"],
                "preview": txt[:140],
                "chars": len(txt),
                "truncated": len(txt) > 140,
            })
        elif stype == "storage":
            txt = str(params.get("text") or "").strip()
            st_item = {
                "step_id": step["id"],
                "preview": txt[:140],
                "chars": len(txt),
                "truncated": len(txt) > 140,
            }
            if params.get("artifact_id"):
                aid_str = str(params["artifact_id"])
                st_item["artifact_id"] = aid_str[:120]
            if params.get("artifact_type"):
                st_item["artifact_type"] = str(params["artifact_type"])[:64]
            storage_steps.append(st_item)
        elif stype == "memory.record":
            sum_txt = str(params.get("summary") or "").strip()
            rec_item = {
                "step_id": step["id"],
                "kind": params.get("kind"),
                "knowledge_state": params.get("knowledge_state", "hypothesis"),
                "title": str(params.get("title") or "")[:140],
                "summary_preview": sum_txt[:140],
                "summary_chars": len(sum_txt),
                "summary_truncated": len(sum_txt) > 140,
            }
            if params.get("entry_id"):
                rec_item["entry_id"] = params["entry_id"]
            if params.get("tags"):
                rec_item["tags"] = list(params["tags"])
            for field in ("verified_by", "evidence_from"):
                if params.get(field):
                    rec_item[field] = params[field]
            memory_records.append(rec_item)
        elif stype == "memory.recall":
            q_txt = str(params.get("query") or "").strip()
            rd_item = {
                "step_id": step["id"],
                "type": stype,
                "query_preview": q_txt[:140],
                "query_chars": len(q_txt),
                "query_truncated": len(q_txt) > 140,
            }
            if params.get("kinds"):
                rd_item["kinds"] = list(params["kinds"])
            memory_reads.append(rd_item)
        elif stype == "memory.brief":
            q_txt = str(params.get("question") or "").strip()
            memory_reads.append({
                "step_id": step["id"],
                "type": stype,
                "question_preview": q_txt[:140],
                "question_chars": len(q_txt),
                "question_truncated": len(q_txt) > 140,
                "include_past_runs": params.get("include_past_runs", True),
                "include_learnings": bool(params.get("include_learnings", False)),
                "for_planning": bool(params.get("for_planning", False)),
            })
        elif stype == "gate":
            q_txt = str(params.get("question") or "").strip()
            hp_item = {
                "step_id": step["id"],
                "type": stype,
                "preview": q_txt[:140],
                "chars": len(q_txt),
                "truncated": len(q_txt) > 140,
            }
            if params.get("options"):
                hp_item["options"] = [str(o)[:80] for o in list(params["options"])[:10]]
            human_prompts.append(hp_item)
        elif stype == "checklist":
            item_texts = [
                str(it.get("text") if isinstance(it, dict) else it or "").strip()
                for it in (params.get("items") or ())
            ]
            joined = " | ".join(t for t in item_texts if t)
            human_prompts.append({
                "step_id": step["id"],
                "type": stype,
                "preview": joined[:140],
                "chars": len(joined),
                "truncated": len(joined) > 140,
                "item_count": len(item_texts),
            })
        elif stype == "condition":
            expr_txt = str(params.get("expr") or "").strip()
            if expr_txt:
                step_conditions.append({
                    "step_id": step["id"],
                    "kind": "condition",
                    "preview": expr_txt[:140],
                    "chars": len(expr_txt),
                    "truncated": len(expr_txt) > 140,
                })
        elif stype == "compare":
            cmp_item = {"step_id": step["id"], "type": "compare", "step": params.get("step")}
            if params.get("metrics"):
                cmp_item["metrics"] = [str(m)[:80] for m in list(params["metrics"])[:20]]
            if params.get("baseline_run"):
                br = str(params["baseline_run"])
                cmp_item["baseline_run"] = br[:140]
                cmp_item["baseline_run_truncated"] = len(br) > 140
            other_steps.append(cmp_item)
        elif stype == "scenario":
            sub_item = {
                "step_id": step["id"],
                "scenario": params.get("scenario"),
            }
            if params.get("scope"):
                sub_item["scope"] = params["scope"]
            if isinstance(params.get("inputs"), dict) and params["inputs"]:
                in_prev = {}
                for ik, iv in sorted(params["inputs"].items()):
                    sv = json.dumps(iv, ensure_ascii=False) if isinstance(iv, (list, dict, bool, int, float)) else str(iv)
                    in_prev[ik] = {"preview": sv[:140], "chars": len(sv), "truncated": len(sv) > 140}
                sub_item["inputs"] = in_prev
            sub_scenarios.append(sub_item)
        else:
            # Fail-closed for any future/unknown step type.
            other_steps.append({"step_id": step["id"], "type": str(stype or "")})
        for chk in step.get("checks") or ():
            ckind = chk.get("kind")
            if ckind:
                checks.add(ckind)
                cd = {"step_id": step["id"], "kind": ckind}
                if "path" in chk and chk["path"] is not None:
                    p_str = str(chk["path"])
                    cd["path"] = p_str[:200]
                    if len(p_str) > 200:
                        cd["path_truncated"] = True
                if "mode" in chk and chk["mode"] is not None:
                    cd["mode"] = str(chk["mode"])[:40]
                if "count" in chk and chk["count"] is not None:
                    cd["count"] = chk["count"]
                if "expect" in chk and chk["expect"] is not None:
                    cd["expect"] = chk["expect"]
                if len(check_details) < 100:
                    check_details.append(cd)
    secrets = sorted(
        name for name, spec in (definition.get("inputs") or {}).items()
        if isinstance(spec, dict) and spec.get("type") == "secret"
    )
    input_surfaces = []
    for name, spec in sorted((definition.get("inputs") or {}).items()):
        if not isinstance(spec, dict):
            continue
        surf = {}
        ititle = str(spec.get("title") or "").strip()
        if ititle:
            surf["title_preview"] = ititle[:140]
            surf["title_chars"] = len(ititle)
            surf["title_truncated"] = len(ititle) > 140
        idesc = str(spec.get("description") or "").strip()
        if idesc:
            surf["description_preview"] = idesc[:140]
            surf["description_chars"] = len(idesc)
            surf["description_truncated"] = len(idesc) > 140
        if isinstance(spec.get("options"), list) and spec["options"]:
            opts = [str(o) for o in spec["options"]]
            surf["options_preview"] = [o[:80] for o in opts[:10]]
            surf["options_count"] = len(opts)
            surf["options_truncated"] = len(opts) > 10 or any(len(o) > 80 for o in opts[:10])
        if "default" in spec and spec.get("type") != "secret":
            dval = spec["default"]
            if isinstance(dval, str):
                dtxt = dval.strip()
            elif isinstance(dval, list):
                dtxt = ", ".join(str(x) for x in dval).strip()
            else:
                dtxt = str(dval).strip() if dval is not None else ""
            if dtxt:
                surf["default_preview"] = dtxt[:140]
                surf["default_chars"] = len(dtxt)
                surf["default_truncated"] = len(dtxt) > 140
        if surf:
            surf["input"] = name
            input_surfaces.append(surf)
    title_txt = str(definition.get("title") or "").strip()
    desc_txt = str(definition.get("description") or "").strip()
    run_title_txt = str(definition.get("run_title") or "").strip()
    wtu = str(definition.get("when_to_use") or "").strip()
    category_txt = str(definition.get("category") or "").strip()
    tags_list = [str(t) for t in (definition.get("tags") or ()) if isinstance(t, str) and t.strip()]
    layout_obj = definition.get("layout") if isinstance(definition.get("layout"), dict) and definition.get("layout") else None
    out = {
        "commands": commands,
        "skills": skills,
        "instructions": instructions,
        "storage_steps": storage_steps,
        "memory_records": memory_records,
        "memory_reads": memory_reads,
        "human_prompts": human_prompts,
        "other_steps": other_steps,
        "secrets": secrets,
        "checks": sorted(checks),
        # Every external scenario file carries user-facing text and must be explicitly trusted by SHA-256 on first import.
        "requires_trust": True,
    }
    if title_txt:
        out["title"] = title_txt[:200]
        out["title_chars"] = len(title_txt)
        out["title_truncated"] = len(title_txt) > 200
    if desc_txt:
        out["description"] = desc_txt[:200]
        out["description_chars"] = len(desc_txt)
        out["description_truncated"] = len(desc_txt) > 200
    if run_title_txt:
        out["run_title"] = run_title_txt[:200]
        out["run_title_chars"] = len(run_title_txt)
        out["run_title_truncated"] = len(run_title_txt) > 200
    if wtu:
        out["when_to_use"] = wtu[:200]
        out["when_to_use_chars"] = len(wtu)
        out["when_to_use_truncated"] = len(wtu) > 200
    if category_txt:
        out["category"] = category_txt[:60]
    if step_titles:
        out["step_titles"] = step_titles
    if step_conditions:
        out["step_conditions"] = step_conditions
    if step_matrices:
        out["step_matrices"] = step_matrices
    if check_details:
        out["check_details"] = check_details
    if input_surfaces:
        out["input_surfaces"] = input_surfaces
    if sub_scenarios:
        out["sub_scenarios"] = sub_scenarios
    if tags_list:
        out["tags"] = [t[:80] for t in tags_list[:20]]
        if len(tags_list) > 20:
            out["tags_truncated"] = True
    if layout_obj is not None:
        raw_layout = json.dumps(layout_obj, ensure_ascii=False, separators=(",", ":"))
        out["layout_bytes"] = len(raw_layout.encode("utf-8"))
        out["layout_keys"] = sorted(str(k)[:60] for k in layout_obj)[:20]
        out["layout_preview"] = raw_layout[:200]
        out["layout_truncated"] = len(raw_layout) > 200
    return out


def _trust_key(project_id, sha256):
    if project_id is None:
        return f"{TRUST_V2_PREFIX}global:{sha256}"
    return f"{TRUST_V2_PREFIX}project:{len(project_id)}:{project_id}:{sha256}"


def _r4_trust_key(project_id, sha256):
    if project_id is None:
        return f"{TRUST_PREFIX}global:{sha256}"
    return f"{TRUST_PREFIX}project:{len(project_id)}:{project_id}:{sha256}"


def _legacy_trust_key(project_id, sha256):
    return f"{TRUST_PREFIX}{project_id or '_global'}:{sha256}"


def _is_trusted(conn, eff_project, sha):
    """Check trust across v2 and legacy keys while strictly verifying stored JSON project_id and sha256."""
    keys = [_trust_key(eff_project, sha), _r4_trust_key(eff_project, sha)]
    if eff_project != "_global":
        keys.append(_legacy_trust_key(eff_project, sha))
    for k in keys:
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (k,)).fetchone()
        if row is None or not row[0]:
            continue
        try:
            parsed = json.loads(row[0])
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict) and parsed.get("project_id") == eff_project and parsed.get("sha256") == sha:
            return True
    return False


def export_scenario(conn, api, scenario_id, *, project_id=None, scope=None, checked_project=None):
    """Export one stored scenario or built-in template with its canonical SHA-256 and security summary."""
    eff_project = project_id if project_id is not None else checked_project
    if project_id is not None:
        api.require_project(conn, project_id)
    if scope == "builtin":
        rec = scenarios.builtin_templates().get(scenario_id)
    elif scope == "global":
        rec = _resolve_safe(conn, api, scenario_id, None, scope="global")
    else:
        rec = _resolve_safe(conn, api, scenario_id, eff_project)
    if rec is None:
        raise api.NotFoundError(scenario_registry.unknown_scenario_message(scenario_id))
    defn = rec["definition"]
    sha = scenario_format.digest(defn)
    ref_blocks, missing_blocks = scenario_compose.inspect_references(
        defn, lambda sid, scope=None: scenarios.resolve(conn, sid, eff_project, scope=scope, include_retired_builtin=True)
    )
    out = {
        "view": "scenario-export",
        "id": defn["id"],
        "scope": rec["scope"],
        "project_id": rec.get("project_id"),
        "sha256": sha,
        "security_summary": security_summary(defn),
        "definition": defn,
    }
    if ref_blocks or missing_blocks:
        out["referenced_scenarios"] = ref_blocks
        out["missing_scenarios"] = missing_blocks
    return out


def import_scenario(conn, api, raw_definition, *, scope="project", project_id=None, checked_project=None,
                    trust_sha256=None, replace=False, inspect=False, author=None):
    """Import or inspect a scenario JSON definition with canonical SHA-256 trust bound to (scope, project_id, sha256)."""
    if inspect and (trust_sha256 is not None or replace):
        raise scenario_runs._failure(api, "--inspect cannot be combined with --trust-sha256 or --replace", "usage_error")
    author = author or rules.current_author()
    if scope == "project":
        eff_project = project_id if project_id is not None else checked_project
        if not eff_project:
            raise scenario_runs._failure(api, "Project import requires --project ID or --project-path", "invalid_input")
        api.require_project(conn, eff_project)
        _check_project_binding(eff_project, checked_project, api, "Scenario import")
    else:
        eff_project = None

    try:
        defn = scenario_format.normalize(raw_definition)
    except scenario_format.UnsupportedVersion as exc:
        raise scenario_runs._failure(api, str(exc), "unsupported_scenario") from exc
    except scenario_format.FormatError as exc:
        raise scenario_runs._failure(api, str(exc), "invalid_scenario") from exc

    sha = scenario_format.digest(defn)
    sec = security_summary(defn)
    tkey = _trust_key(eff_project, sha)
    already_trusted = _is_trusted(conn, eff_project, sha)
    existing_key = scenarios.storage_key(scope, defn["id"], eff_project)
    existing_row = conn.execute("SELECT CAST(value AS BLOB) FROM metadata WHERE key = ?", (existing_key,)).fetchone()
    prior_def = None
    if existing_row is not None:
        try:
            raw_existing = json.loads(existing_row[0].decode("utf-8"))
            if isinstance(raw_existing, dict) and isinstance(raw_existing.get("definition"), dict):
                prior_def = raw_existing["definition"]
        except (UnicodeDecodeError, ValueError, TypeError):
            prior_def = None
    prior_triples = {
        (st.get("id"), (st.get("params") or {}).get("scope"), (st.get("params") or {}).get("scenario"))
        for st in (prior_def or {}).get("steps", ())
        if isinstance(st, dict) and st.get("type") == "scenario"
    }
    retired_refs = scenarios.find_retired_block_refs(
        conn, eff_project, defn, prior_definition=prior_def if replace else None
    )
    if retired_refs and prior_triples and not replace:
        retired_refs = [
            dict(r, grandfathered_on_replace=((r["step_id"], r["scope"], r["scenario"]) in prior_triples))
            for r in retired_refs
        ]
    retired_warnings = [
        f"Step '{r['step_id']}' references retired built-in '{r['scenario']}': {r['hint']}"
        + (" (grandfathered if imported with --replace)" if r.get("grandfathered_on_replace") else "")
        for r in retired_refs
    ]

    if inspect:
        out_inspect = {
            "view": "scenario-import",
            "status": "inspect",
            "id": defn["id"],
            "scope": scope,
            "project_id": eff_project,
            "sha256": sha,
            "requires_trust": bool(sec["requires_trust"]),
            "already_trusted": bool(already_trusted),
            "exists": existing_row is not None,
            "security_summary": sec,
        }
        if retired_refs:
            out_inspect["retired_subscenarios"] = retired_refs
            out_inspect["warnings"] = retired_warnings
        return out_inspect

    # Always verify an explicitly supplied --trust-sha256 pin even if already trusted or trust-exempt.
    if trust_sha256 is not None:
        provided = str(trust_sha256).strip().lower()
        if not provided or provided != sha:
            raise scenario_runs._failure(
                api, f"Digest mismatch: scenario SHA-256 is {sha}, but --trust-sha256 was {provided[:80] or '<empty>'}",
                "digest_mismatch",
            )

    should_record_trust = False
    if sec["requires_trust"] and not already_trusted:
        if trust_sha256 is None:
            extra_trust = {"retired_subscenarios": retired_refs, "warnings": retired_warnings} if retired_refs else {}
            raise scenario_runs._failure(
                api,
                f"Scenario '{defn['id']}' requires explicit SHA-256 trust; inspect security_summary and re-run with --trust-sha256 {sha}",
                "trust_required",
                view="scenario-import",
                status="trust_required",
                id=defn["id"],
                scope=scope,
                project_id=eff_project,
                sha256=sha,
                security_summary=sec,
                note="Review security_summary and re-run with --trust-sha256 " + sha,
                **extra_trust,
            )
        should_record_trust = True
    if existing_row is not None:
        if not replace:
            raise scenario_runs._failure(
                api, f"Scenario '{defn['id']}' already exists in {scope} scope; pass --replace to update it",
                "conflict",
            )
        expected_updated_at = scenarios._stored_version(existing_row[0])
        req = {
            "action": "update",
            "id": defn["id"],
            "scope": scope,
            "definition": defn,
            "expected_updated_at": expected_updated_at,
            "source": "import:" + sha[:12],
        }
    else:
        req = {
            "action": "add",
            "scope": scope,
            "definition": defn,
            "source": "import:" + sha[:12],
        }
    if scope == "project":
        req["project"] = eff_project

    res = scenarios.change(conn, req, api, checked_project=checked_project, author=author)
    if should_record_trust:
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
            (tkey, json.dumps({"sha256": sha, "project_id": eff_project, "scenario_id": defn["id"], "by": author.by})),
        )
    res["view"] = "scenario-import"
    res["sha256"] = sha
    res["security_summary"] = sec
    return res


# ---------------------------------------------------------------- 3. Golden Cases & CLI Eval


def _golden_key(case_id, project_id=None):
    if project_id is None:
        return f"{GOLDEN_PREFIX}global:{case_id}"
    return f"{GOLDEN_PREFIX}project:{len(project_id)}:{project_id}:{case_id}"


def _golden_legacy_key(case_id):
    return GOLDEN_PREFIX + str(case_id)


def _decode_golden_row(row, case_id, api):
    if row is None or not row[0]:
        return None
    try:
        parsed = json.loads(row[0])
    except (ValueError, TypeError) as exc:
        raise scenario_runs._failure(api, f"Corrupt golden case '{case_id}'", "invalid_scenario") from exc
    if not isinstance(parsed, dict):
        raise scenario_runs._failure(api, f"Corrupt golden case '{case_id}'", "invalid_scenario")
    return parsed


def _all_golden_entries(conn):
    rows = conn.execute(
        "SELECT key, value FROM metadata WHERE key >= ? AND key < ? ORDER BY key",
        (GOLDEN_PREFIX, GOLDEN_PREFIX[:-1] + ";"),
    ).fetchall()
    scoped = []
    legacy = []
    global_pfx = GOLDEN_PREFIX + "global:"
    proj_pfx = GOLDEN_PREFIX + "project:"
    for k, raw in rows:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict) and parsed.get("id"):
            if k.startswith(global_pfx) or k.startswith(proj_pfx):
                scoped.append((k, parsed))
            else:
                legacy.append((k, parsed))
    return scoped + legacy


def _delete_owned_legacy_golden(conn, case_id, eff_project):
    lkey = _golden_legacy_key(case_id)
    lrow = conn.execute("SELECT value FROM metadata WHERE key = ?", (lkey,)).fetchone()
    if not lrow or not lrow[0]:
        return
    try:
        lobj = json.loads(lrow[0])
        if isinstance(lobj, dict) and lobj.get("project_id") == eff_project:
            conn.execute("DELETE FROM metadata WHERE key = ?", (lkey,))
    except (ValueError, TypeError):
        pass


def _validate_golden_bug_list(items, label, api, *, required=False):
    if items is None:
        if required:
            raise scenario_runs._failure(api, f"Golden case requires non-empty {label}", "invalid_input")
        return []
    if not isinstance(items, list) or len(items) > MAX_GOLDEN_ITEMS or (required and not items):
        raise scenario_runs._failure(api, f"{label} must be a list of 1..{MAX_GOLDEN_ITEMS} objects", "invalid_input")
    cleaned = []
    seen_ids = set()
    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise scenario_runs._failure(api, f"{label}[{idx}] must be an object", "invalid_input")
        bid = str(raw.get("id") or f"{label}-{idx + 1}").strip()
        if not bid or len(bid) > 80 or bid in seen_ids:
            raise scenario_runs._failure(api, f"{label}[{idx}].id must be unique non-empty text <= 80 chars", "invalid_input")
        seen_ids.add(bid)
        rel, err = scenario_findings._safe_rel_repo_path(raw.get("file"))
        if err:
            raise scenario_runs._failure(api, f"{label}[{idx}].file: {err}", "invalid_input")
        lr = raw.get("line_range")
        if lr is not None:
            if (not isinstance(lr, list) or len(lr) != 2
                    or any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in lr) or lr[1] < lr[0]):
                raise scenario_runs._failure(api, f"{label}[{idx}].line_range must be [start, end] positive ints", "invalid_input")
            lr = [lr[0], lr[1]]
        syms = raw.get("symbols") or []
        if not isinstance(syms, list) or len(syms) > 20 or not all(isinstance(s, str) and s.strip() for s in syms):
            raise scenario_runs._failure(api, f"{label}[{idx}].symbols must be a list of <= 20 strings", "invalid_input")
        syms = [s.strip().lower() for s in syms]
        if lr is None and not syms:
            raise scenario_runs._failure(api, f"{label}[{idx}] needs line_range and/or symbols", "invalid_input")
        desc = str(raw.get("description") or "").strip()[:500]
        cleaned.append({"id": bid, "file": rel, "line_range": lr, "symbols": syms, "description": desc})
    return cleaned


def golden_add(conn, api, case_obj, *, project_id=None, global_scope=False, checked_project=None, author=None, now_override=None):
    """Add or update a fixed-commit (hex SHA) golden bug benchmark case scoped to a project or global."""
    author = author or rules.current_author()
    at_iso = scenario_runs._format_iso(scenario_runs._now_dt(api, now_override))
    if not isinstance(case_obj, dict):
        raise scenario_runs._failure(api, "Golden case must be a JSON object", "invalid_input")
    cid = case_obj.get("id")
    if not isinstance(cid, str) or not scenario_format.SCENARIO_ID.fullmatch(cid):
        raise scenario_runs._failure(api, scenario_format.SCENARIO_ID_HELP, "invalid_input")
    title = str(case_obj.get("title") or cid).strip()[:200]
    has_body_proj = "project_id" in case_obj
    body_proj = case_obj.get("project_id")
    if body_proj is not None:
        if not isinstance(body_proj, str) or not body_proj.strip():
            raise scenario_runs._failure(api, "Golden case project_id must be a non-empty string or null", "invalid_input")
        body_proj = body_proj.strip()
    if global_scope:
        if project_id is not None or body_proj is not None:
            raise scenario_runs._failure(
                api,
                f"Global golden case '{cid}' cannot be combined with --project or case project_id",
                "project_mismatch",
            )
        eff_project = None
    elif has_body_proj and body_proj is None:
        if project_id is not None or checked_project is not None:
            raise scenario_runs._failure(
                api,
                f"Global golden case '{cid}' (project_id: null) cannot be combined with --project or --project-path; pass --global",
                "project_mismatch",
            )
        eff_project = None
    else:
        if project_id is not None and body_proj is not None and project_id != body_proj:
            raise scenario_runs._failure(
                api,
                f"Golden case '{cid}' project_id '{body_proj}' does not match --project '{project_id}'",
                "project_mismatch",
            )
        eff_project = project_id if project_id is not None else (body_proj if body_proj is not None else checked_project)
        if eff_project is not None:
            api.require_project(conn, eff_project)
            _check_project_binding(eff_project, checked_project, api, f"Golden case '{cid}'")
    base_rev = str(case_obj.get("base_rev") or "").strip()
    head_rev = str(case_obj.get("head_rev") or "").strip()
    if not _COMMIT_SHA.fullmatch(base_rev) or not _COMMIT_SHA.fullmatch(head_rev):
        raise scenario_runs._failure(
            api, "Golden case base_rev and head_rev must be fixed Git commit SHAs (7-64 hex characters, not floating branch names)",
            "invalid_input",
        )
    expected_bugs = _validate_golden_bug_list(case_obj.get("expected_bugs"), "expected_bugs", api, required=True)
    known_traps = _validate_golden_bug_list(case_obj.get("known_traps"), "known_traps", api, required=False)
    as_of_iso = case_obj.get("commit_time")
    if as_of_iso is not None:
        if not isinstance(as_of_iso, str) or not as_of_iso.strip():
            raise scenario_runs._failure(api, "commit_time must be an ISO-8601 UTC timestamp with timezone", "invalid_input")
        try:
            parsed_dt = datetime.fromisoformat(as_of_iso.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise scenario_runs._failure(api, "commit_time must be an ISO-8601 timestamp", "invalid_input") from exc
        if parsed_dt.tzinfo is None:
            raise scenario_runs._failure(api, "commit_time must include a timezone offset or 'Z'", "invalid_input")
        as_of_iso = scenario_runs._format_iso(parsed_dt.astimezone(timezone.utc))

    stored = {
        "id": cid,
        "title": title,
        "project_id": eff_project,
        "base_rev": base_rev,
        "head_rev": head_rev,
        "commit_time": as_of_iso,
        "expected_bugs": expected_bugs,
        "known_traps": known_traps,
        "updated_at": at_iso,
        "updated_by": author.by,
    }
    encoded = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_GOLDEN_BYTES:
        raise scenario_runs._failure(api, f"Golden case exceeds {MAX_GOLDEN_BYTES} bytes", "limit")
    conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (_golden_key(cid, eff_project), encoded))
    _delete_owned_legacy_golden(conn, cid, eff_project)
    return {"view": "scenario-golden", "status": "saved", "case": stored}


def golden_get(conn, api, case_id, *, project_id=None, global_scope=False):
    """Resolve a golden case by explicit global scope, (project -> global) fallback, or unambiguous unscoped lookup."""
    if global_scope:
        if project_id is not None:
            raise scenario_runs._failure(
                api, f"Cannot combine --global with --project when resolving golden case '{case_id}'", "project_mismatch"
            )
        grow = conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_key(case_id, None),)).fetchone()
        gfound = _decode_golden_row(grow, case_id, api)
        if gfound is not None:
            return gfound
        lrow = conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),)).fetchone()
        lfound = _decode_golden_row(lrow, case_id, api)
        if lfound is not None and lfound.get("project_id") is None:
            return lfound
        foreign = [c.get("project_id") for _, c in _all_golden_entries(conn) if c.get("id") == case_id and c.get("project_id") is not None]
        if foreign:
            raise scenario_runs._failure(
                api,
                f"Golden case '{case_id}' belongs to project '{foreign[0]}', not global scope",
                "project_mismatch",
            )
        raise api.NotFoundError("Unknown golden case: " + str(case_id))

    if project_id is not None:
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_key(case_id, project_id),)).fetchone()
        found = _decode_golden_row(row, case_id, api)
        if found is not None:
            return found
        grow = conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_key(case_id, None),)).fetchone()
        gfound = _decode_golden_row(grow, case_id, api)
        if gfound is not None:
            return gfound
        # Legacy flat key fallback
        lrow = conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),)).fetchone()
        lfound = _decode_golden_row(lrow, case_id, api)
        if lfound is not None and lfound.get("project_id") in (project_id, None):
            return lfound
        foreign = [c.get("project_id") for _, c in _all_golden_entries(conn) if c.get("id") == case_id and c.get("project_id") not in (None, project_id)]
        if foreign:
            raise scenario_runs._failure(
                api,
                f"Golden case '{case_id}' belongs to project '{foreign[0]}', not '{project_id}'",
                "project_mismatch",
            )
        raise api.NotFoundError("Unknown golden case: " + str(case_id))

    # Surface corrupt global/legacy JSON rows deterministically before scanning valid entries
    _decode_golden_row(conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_key(case_id, None),)).fetchone(), case_id, api)
    _decode_golden_row(conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),)).fetchone(), case_id, api)

    seen_scopes = set()
    matches = []
    for _, c in _all_golden_entries(conn):
        if c.get("id") != case_id:
            continue
        sc = c.get("project_id")
        if sc in seen_scopes:
            continue
        seen_scopes.add(sc)
        matches.append(c)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        projs = ", ".join(sorted({"global" if c.get("project_id") is None else str(c.get("project_id")) for c in matches}))
        raise scenario_runs._failure(
            api,
            f"Golden case '{case_id}' exists in multiple scopes ({projs}); pass --global, --project, or --project-path",
            "project_mismatch",
        )
    raise api.NotFoundError("Unknown golden case: " + str(case_id))


def golden_list(conn, *, project_id=None, global_scope=False, api=None):
    if project_id is not None and api is not None:
        api.require_project(conn, project_id)
    seen = set()
    cases = []
    for _, c in _all_golden_entries(conn):
        cid = c.get("id")
        cproj = c.get("project_id")
        if global_scope and cproj is not None:
            continue
        if project_id is not None and cproj != project_id:
            continue
        dedup_key = (cproj, cid)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        cases.append(c)
    cases.sort(key=lambda item: (item.get("project_id") or "", item.get("id") or ""))
    return {"view": "scenario-golden-list", "cases": cases}


def golden_remove(conn, api, case_id, *, project_id=None, global_scope=False, checked_project=None):
    if global_scope:
        if project_id is not None:
            raise scenario_runs._failure(
                api, f"Cannot combine --global with --project when removing '{case_id}'",
                "project_mismatch",
            )
        target_key = _golden_key(case_id, None)
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (target_key,)).fetchone()
        if row and row[0]:
            conn.execute("DELETE FROM metadata WHERE key = ?", (target_key,))
            _delete_owned_legacy_golden(conn, case_id, None)
            return {"view": "scenario-golden", "status": "removed", "id": case_id, "project_id": None}
        lrow = conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),)).fetchone()
        lfound = _decode_golden_row(lrow, case_id, api)
        if lfound is not None and lfound.get("project_id") is None:
            conn.execute("DELETE FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),))
            return {"view": "scenario-golden", "status": "removed", "id": case_id, "project_id": None}
        foreign = [c.get("project_id") for _, c in _all_golden_entries(conn) if c.get("id") == case_id and c.get("project_id") is not None]
        if foreign:
            raise scenario_runs._failure(
                api, f"Golden case '{case_id}' belongs to project '{foreign[0]}', not global scope",
                "project_mismatch",
            )
        raise api.NotFoundError("Unknown golden case: " + str(case_id))

    if project_id is not None and checked_project is not None and project_id != checked_project:
        raise scenario_runs._failure(
            api, f"--project '{project_id}' does not match --project-path project '{checked_project}'",
            "project_mismatch",
        )
    eff_project = project_id if project_id is not None else checked_project
    if eff_project is not None:
        api.require_project(conn, eff_project)
        target_key = _golden_key(case_id, eff_project)
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (target_key,)).fetchone()
        if row and row[0]:
            conn.execute("DELETE FROM metadata WHERE key = ?", (target_key,))
            _delete_owned_legacy_golden(conn, case_id, eff_project)
            return {"view": "scenario-golden", "status": "removed", "id": case_id, "project_id": eff_project}
        lrow = conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),)).fetchone()
        lfound = _decode_golden_row(lrow, case_id, api)
        if lfound is not None and lfound.get("project_id") == eff_project:
            conn.execute("DELETE FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),))
            return {"view": "scenario-golden", "status": "removed", "id": case_id, "project_id": eff_project}
        others = [c.get("project_id") for _, c in _all_golden_entries(conn) if c.get("id") == case_id]
        if others:
            owner = others[0] or "global"
            raise scenario_runs._failure(
                api, f"Golden case '{case_id}' belongs to '{owner}', not project '{eff_project}'",
                "project_mismatch",
            )
        raise api.NotFoundError("Unknown golden case: " + str(case_id))

    # No project or --global passed: fail closed if multiple scopes own case_id or if a project owns it.
    owners = sorted({"global" if c.get("project_id") is None else str(c.get("project_id")) for _, c in _all_golden_entries(conn) if c.get("id") == case_id})
    if len(owners) > 1:
        raise scenario_runs._failure(
            api,
            f"Golden case '{case_id}' exists in multiple scopes ({', '.join(owners)}); pass --global, --project, or --project-path to remove one",
            "project_mismatch",
        )
    if len(owners) == 1 and owners[0] != "global":
        raise scenario_runs._failure(
            api,
            f"Golden case '{case_id}' belongs to project '{owners[0]}'; pass --project {owners[0]} or --project-path to remove it",
            "project_mismatch",
        )
    target_global = _golden_key(case_id, None)
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (target_global,)).fetchone()
    if row and row[0]:
        conn.execute("DELETE FROM metadata WHERE key = ?", (target_global,))
        _delete_owned_legacy_golden(conn, case_id, None)
        return {"view": "scenario-golden", "status": "removed", "id": case_id, "project_id": None}
    lrow = conn.execute("SELECT value FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),)).fetchone()
    lfound = _decode_golden_row(lrow, case_id, api)
    if lfound is not None and lfound.get("project_id") is None:
        conn.execute("DELETE FROM metadata WHERE key = ?", (_golden_legacy_key(case_id),))
        return {"view": "scenario-golden", "status": "removed", "id": case_id, "project_id": None}
    raise api.NotFoundError("Unknown golden case: " + str(case_id))


def _match_quality(finding, spec):
    """Return match priority tuple (lower is better) or None if finding does not match spec.

    Severity-agnostic: requires same normalized file AND (line/end_line overlap within range±slop OR word-boundary symbol hit).
    """
    if scenario_findings._normalize_file(finding.get("file") or "") != spec["file"]:
        return None
    lr = spec.get("line_range")
    line = finding.get("line")
    end_line = finding.get("end_line")
    exact_line = False
    line_hit = False
    if lr is not None and isinstance(line, int) and not isinstance(line, bool):
        f_end = end_line if (isinstance(end_line, int) and not isinstance(end_line, bool) and end_line >= line) else line
        exact_line = line <= lr[1] and f_end >= lr[0]
        line_hit = line <= (lr[1] + _LINE_SLOP) and f_end >= (lr[0] - _LINE_SLOP)
    syms = set(spec.get("symbols") or ())
    sym_hit = False
    if syms:
        hay_text = (finding.get("title") or "") + " " + (finding.get("evidence") or "")
        hay_ids = scenario_findings._extract_identifiers(hay_text)
        hay_low = hay_text.lower()
        sym_hit = any(
            s in hay_ids or bool(re.search(r"(?<![A-Za-z0-9_])" + re.escape(s) + r"(?![A-Za-z0-9_])", hay_low))
            for s in syms
        )
    if lr is not None and syms:
        if not (line_hit or sym_hit):
            return None
        return (0 if (exact_line and sym_hit) else (1 if (line_hit and sym_hit) else (2 if line_hit else 3)),)
    if lr is not None:
        return (0 if exact_line else 1,) if line_hit else None
    return (0,) if sym_hit else None


def _min_cost_max_matching(specs, candidates):
    """Exact maximum-cardinality, minimum-cost bipartite matching (SPFA successive shortest paths, stdlib only)."""
    n_left = len(specs)
    ordered = sorted(candidates, key=lambda f: f["finding_id"])
    n_right = len(ordered)
    if not n_left or not n_right:
        return {}
    src = 0
    sink = n_left + n_right + 1
    n_nodes = sink + 1
    adj = [[] for _ in range(n_nodes)]

    def add_edge(u, v, cap, cost):
        adj[u].append([v, cap, cost, len(adj[v])])
        adj[v].append([u, 0, -cost, len(adj[u]) - 1])

    for i in range(n_left):
        add_edge(src, 1 + i, 1, 0)
    for j in range(n_right):
        add_edge(1 + n_left + j, sink, 1, 0)

    stride = max(n_right, 1)
    i_stride = n_left * stride + 1
    q_stride = n_left * n_left * i_stride + 1
    has_any = False
    for i, spec in enumerate(specs):
        for j, finding in enumerate(ordered):
            q = _match_quality(finding, spec)
            if q is not None:
                has_any = True
                weight = q[0] * q_stride + i * i_stride + j
                add_edge(1 + i, 1 + n_left + j, 1, weight)
    if not has_any:
        return {}

    inf = max(10**18, (4 * n_left + 1) * q_stride)
    while True:
        dist = [inf] * n_nodes
        parent_v = [-1] * n_nodes
        parent_e = [-1] * n_nodes
        in_q = [False] * n_nodes
        dist[src] = 0
        queue = [src]
        in_q[src] = True
        head = 0
        while head < len(queue):
            u = queue[head]
            head += 1
            in_q[u] = False
            du = dist[u]
            for idx, (v, cap, cost, _rev) in enumerate(adj[u]):
                if cap > 0 and du + cost < dist[v]:
                    dist[v] = du + cost
                    parent_v[v] = u
                    parent_e[v] = idx
                    if not in_q[v]:
                        queue.append(v)
                        in_q[v] = True
        if dist[sink] == inf:
            break
        cur = sink
        while cur != src:
            pv = parent_v[cur]
            pe = parent_e[cur]
            edge = adj[pv][pe]
            edge[1] -= 1
            adj[cur][edge[3]][1] += 1
            cur = pv

    matches = {}
    for i in range(n_left):
        for v, cap, _cost, _rev in adj[1 + i]:
            if 1 + n_left <= v < sink and cap == 0:
                matches[i] = ordered[v - 1 - n_left]
                break
    return matches


def _score_single_run(conn, api, case, run_id):
    run_row = scenario_runs._load_run(conn, run_id, api)
    defn = json.loads(run_row["definition_json"])
    step_rows = scenario_runs._load_steps(conn, run_id)
    deduped, _ = scenario_review._extract_run_findings(defn, step_rows)
    active = [f for f in deduped if f["status"] != "disproved"]

    # Joint 1-to-1 exact maximum-cardinality, minimum-cost bipartite matching over expected_bugs + known_traps
    # so a sloppy +-5-line match on a missed expected_bug cannot steal an exact known_trap hit (`P6-CRIT-03`).
    expected_list = list(case["expected_bugs"])
    traps_list = list(case.get("known_traps") or ())
    n_expected = len(expected_list)
    joint_matches = _min_cost_max_matching(expected_list + traps_list, active)
    matched_finding_ids = {f["finding_id"] for f in joint_matches.values()}

    detected = []
    missed = []
    for exp_idx, exp in enumerate(expected_list):
        hit = joint_matches.get(exp_idx)
        if hit is not None:
            detected.append({
                "bug_id": exp["id"],
                "file": exp["file"],
                "matched_finding_id": hit["finding_id"],
                "reported_severity": hit["severity"],
                "title": hit["title"],
            })
        else:
            missed.append({"bug_id": exp["id"], "file": exp["file"], "description": exp.get("description", "")})

    traps_triggered = []
    for trap_idx, trap in enumerate(traps_list):
        hit = joint_matches.get(n_expected + trap_idx)
        if hit is not None:
            traps_triggered.append({
                "trap_id": trap["id"],
                "file": trap["file"],
                "matched_finding_id": hit["finding_id"],
                "title": hit["title"],
            })

    extra_unjudged = [
        {"finding_id": f["finding_id"], "file": f["file"], "line": f["line"], "severity": f["severity"], "title": f["title"]}
        for f in active if f["finding_id"] not in matched_finding_ids
    ]
    total_exp = len(case["expected_bugs"])
    recall = round(len(detected) / total_exp, 4) if total_exp else None
    run_meta_score = scenario_runs.get_run_meta(conn, run_id)
    result = {
        "run_id": run_id,
        "scenario_id": run_row["scenario_id"],
        "scenario_version": run_row["scenario_version"],
        "run_status": run_row["status"],
        "base_rev": run_meta_score["base_rev"],
        "head_rev": run_meta_score["head_rev"],
        "memory_mode": run_meta_score.get("memory_mode"),
        "current_fp": bool(run_meta_score.get("current_fp", False)),
        "expected_total": total_exp,
        "detected_count": len(detected),
        "missed_count": len(missed),
        "recall": recall,
        "traps_triggered_count": len(traps_triggered),
        "extra_unjudged_count": len(extra_unjudged),
        "detected": detected,
        "missed": missed,
        "traps_triggered": traps_triggered,
        "extra_unjudged": extra_unjudged,
    }
    legacy_steps = _legacy_target_results(run_row, defn, step_rows)
    if legacy_steps:
        result["target_notice"] = ("The early built-in template used working-tree context. These results may "
                                   "predate the historical-target fix: " + ", ".join(sorted(legacy_steps)) + ".")
    if run_row["status"] != "done":
        result["warning"] = f"Run {run_id} has status '{run_row['status']}' (not 'done'); score may be incomplete"
    return result


def bind_eval_inputs(definition, case, supplied):
    inputs = dict(supplied)
    for key, value in scenario_format.eval_git_inputs(definition, case).items():
        if key in supplied and supplied[key] != value:
            raise scenario_format.FormatError(f"golden case requires {value}", "inputs." + key)
        inputs[key] = value
    focus = (definition.get("inputs") or {}).get("focus", {})
    if focus.get("type") in ("string", "text") and "eval_role" not in focus:
        inputs.setdefault("focus", f"eval:{case['id']}")
    return inputs


def bind_fork_eval_inputs(definition, meta, supplied):
    if not all(meta.get(key) for key in ("case_id", "base_rev", "head_rev")):
        raise scenario_format.FormatError("missing golden case or pinned Git revisions", "eval")
    return bind_eval_inputs(definition, dict(meta, id=meta["case_id"]), supplied)


def validate_stored_eval_inputs(run_row, definition, pins, api):
    if not pins.get("base_rev") or not pins.get("head_rev"):
        raise scenario_runs._failure(api, f"Run {run_row['id']} has no pinned Git revisions", "invalid_input")
    stored_inputs = json.loads(run_row["inputs_json"])
    for key, pinned in scenario_format.eval_git_inputs(definition, pins).items():
        if stored_inputs.get(key) != pinned:
            raise scenario_runs._failure(
                api, f"Run {run_row['id']} input '{key}' differs from its golden case revision", "invalid_input",
            )


def _validate_eval_score_run(conn, api, case_id, case, run_row, *, expected_scenario_id=None, checked_project=None, project_id=None):
    scenario_runs._check_run_project(run_row, checked_project, api)
    if project_id is not None and run_row["project_id"] != project_id:
        raise scenario_runs._failure(
            api, f"Run {run_row['id']} belongs to project '{run_row['project_id'] or 'global'}', not --project '{project_id}'",
            "project_mismatch",
        )
    if case.get("project_id") and run_row["project_id"] != case["project_id"]:
        run_scope = f"project '{run_row['project_id']}'" if run_row["project_id"] else "workspace-wide (no project)"
        raise scenario_runs._failure(
            api, f"Run {run_row['id']} is {run_scope}, not case project '{case['project_id']}'",
            "project_mismatch",
        )
    if expected_scenario_id and run_row["scenario_id"] != expected_scenario_id:
        raise scenario_runs._failure(
            api, f"Run {run_row['id']} is for scenario '{run_row['scenario_id']}', not '{expected_scenario_id}'",
            "invalid_input",
        )
    meta = scenario_runs.decode_run_meta(run_row)
    if run_row["run_kind"] != "eval" or meta.get("case_id") != case_id:
        raise scenario_runs._failure(
            api, f"Run {run_row['id']} must be an eval run for golden case '{case_id}'", "invalid_input",
        )
    expected_scope = "project" if case.get("project_id") else "global"
    if meta.get("case_scope") != expected_scope or meta.get("case_project_id") != case.get("project_id"):
        raise scenario_runs._failure(
            api, f"Run {run_row['id']} has a different or unknown golden case scope", "project_mismatch",
        )
    if any(meta.get(key) != case[key] for key in ("base_rev", "head_rev")):
        raise scenario_runs._failure(
            api, f"Run {run_row['id']} does not pin the revisions of golden case '{case_id}'", "invalid_input",
        )
    validate_stored_eval_inputs(run_row, json.loads(run_row["definition_json"]), case, api)
    if run_row["status"] in ("failed", "cancelled"):
        raise scenario_runs._failure(
            api, f"Cannot score {run_row['status']} run {run_row['id']}", "invalid_state"
        )


def eval_score(
    conn, api, case_id, run_id, *, compare_run_id=None, expected_scenario_id=None,
    project_id=None, global_scope=False, checked_project=None,
):
    """Score a completed (or gate-waiting) eval run against a golden case, optionally with Paired Bug Diff."""
    scenario_runs.require_scenario_schema(conn, api)
    if global_scope and project_id is not None:
        raise scenario_runs._failure(api, "Cannot combine --global with --project", "project_mismatch")
    run_row = scenario_runs._load_run(conn, run_id, api)
    run_meta = scenario_runs.get_run_meta(conn, run_id)
    if project_id is not None:
        api.require_project(conn, project_id)
        _check_project_binding(project_id, checked_project, api, "Scenario eval")
        if run_row["project_id"] != project_id:
            raise scenario_runs._failure(
                api, f"Run {run_id} belongs to project '{run_row['project_id'] or 'global'}', not --project '{project_id}'",
                "project_mismatch",
            )
    if global_scope:
        case = golden_get(conn, api, case_id, global_scope=True)
    elif project_id is not None:
        case = golden_get(conn, api, case_id, project_id=project_id)
    elif run_meta.get("case_id") == case_id and run_meta.get("case_scope") == "global":
        case = golden_get(conn, api, case_id, global_scope=True)
    elif run_meta.get("case_id") == case_id and run_meta.get("case_scope") == "project" and run_meta.get("case_project_id"):
        case = golden_get(conn, api, case_id, project_id=run_meta["case_project_id"])
    else:
        lookup_proj = checked_project if checked_project is not None else run_row["project_id"]
        case = golden_get(conn, api, case_id, project_id=lookup_proj)
    _check_project_binding(case.get("project_id"), checked_project, api, f"Golden case '{case_id}'")
    _validate_eval_score_run(
        conn, api, case_id, case, run_row,
        expected_scenario_id=expected_scenario_id, checked_project=checked_project, project_id=project_id,
    )
    current = _score_single_run(conn, api, case, run_id)
    out = {
        "view": "scenario-eval-score",
        "case_id": case_id,
        "case_title": case["title"],
        "labels_sha256": scenario_format.digest({key: case.get(key, []) for key in ("expected_bugs", "known_traps")}),
        "result": current,
    }
    if compare_run_id:
        prev_row = scenario_runs._load_run(conn, compare_run_id, api)
        if prev_row["project_id"] != run_row["project_id"]:
            raise scenario_runs._failure(
                api,
                f"Cannot compare runs across different project scopes ('{run_row['project_id'] or 'global'}' vs '{prev_row['project_id'] or 'global'}')",
                "project_mismatch",
            )
        _validate_eval_score_run(
            conn, api, case_id, case, prev_row, checked_project=checked_project, project_id=project_id,
        )
        prev = _score_single_run(conn, api, case, compare_run_id)
        cur_caught = {d["bug_id"] for d in current["detected"]}
        prev_caught = {d["bug_id"] for d in prev["detected"]}
        all_bugs = [b["id"] for b in case["expected_bugs"]]
        out["baseline_run_id"] = compare_run_id
        out["baseline_run_status"] = prev["run_status"]
        out["baseline_recall"] = prev["recall"]
        if "warning" in prev:
            out["baseline_warning"] = prev["warning"]
        if "target_notice" in prev:
            out["baseline_target_notice"] = prev["target_notice"]
        out["paired_bug_diff"] = {
            "newly_caught": [b for b in all_bugs if b in cur_caught and b not in prev_caught],
            "regressed_missed": [b for b in all_bugs if b not in cur_caught and b in prev_caught],
            "still_caught": [b for b in all_bugs if b in cur_caught and b in prev_caught],
            "still_missed": [b for b in all_bugs if b not in cur_caught and b not in prev_caught],
            "delta_recall": round((current["recall"] or 0.0) - (prev["recall"] or 0.0), 4),
            "delta_traps": current["traps_triggered_count"] - prev["traps_triggered_count"],
        }
    return out


def eval_start(conn, api, database, scenario_id, case_id, *, memory_mode="clean", current_fp=False,
               project_id=None, global_scope=False, raw_inputs=None, inputs_json=None,
               secrets_runtime=None, checked_project=None, project_path=None, author=None,
               now_override=None, runtime_io=None):
    """Start an isolated `run_kind='eval'` run of `scenario_id` on a fixed-commit golden case."""
    scenario_runs.require_scenario_schema(conn, api)
    if memory_mode not in MEMORY_MODES:
        raise scenario_runs._failure(api, "memory_mode must be one of " + ", ".join(MEMORY_MODES), "invalid_input")
    if current_fp and memory_mode == "clean":
        raise scenario_runs._failure(
            api, "--current-fp cannot be combined with --memory-mode clean", "usage_error"
        )
    if global_scope and project_id is not None:
        raise scenario_runs._failure(api, "Cannot combine --global with --project", "project_mismatch")
    if project_id is not None:
        api.require_project(conn, project_id)
        _check_project_binding(project_id, checked_project, api, "Scenario eval")
    if global_scope:
        case = golden_get(conn, api, case_id, global_scope=True)
    else:
        lookup_proj = project_id if project_id is not None else checked_project
        case = golden_get(conn, api, case_id, project_id=lookup_proj)
    if memory_mode == "as_of_commit" and not case.get("commit_time"):
        raise scenario_runs._failure(
            api, f"memory_mode=as_of_commit requires commit_time on golden case '{case_id}'", "invalid_input"
        )
    _check_project_binding(case.get("project_id"), checked_project, api, f"Golden case '{case_id}'")
    if project_id is not None and case.get("project_id") is not None and project_id != case["project_id"]:
        raise scenario_runs._failure(
            api,
            f"Golden case '{case_id}' belongs to project '{case['project_id']}', not --project '{project_id}'",
            "project_mismatch",
        )
    eff_project = project_id or case.get("project_id") or checked_project
    _check_project_binding(eff_project, checked_project, api, "Scenario eval")

    resolved = _resolve_safe(conn, api, scenario_id, eff_project)
    if resolved is None:
        raise api.NotFoundError(scenario_registry.unknown_scenario_message(scenario_id))
    try:
        extra = scenarios.parse_input_options(resolved["definition"], raw_inputs, inputs_json)
        eval_inputs = bind_eval_inputs(resolved["definition"], case, extra)
    except scenario_format.FormatError as exc:
        raise scenario_runs._failure(api, str(exc), "invalid_input") from exc

    eval_meta = {
        "kind": "eval",
        "case_id": case_id,
        "case_scope": "project" if case.get("project_id") else "global",
        "case_project_id": case.get("project_id"),
        "memory_mode": memory_mode,
        "current_fp": bool(current_fp),
        "base_rev": case["base_rev"],
        "head_rev": case["head_rev"],
        "commit_time": case.get("commit_time"),
    }
    res = scenario_runs.start_run(
        conn, api, database, scenario_id,
        project_id=eff_project, project_path=project_path,
        inputs_json=eval_inputs, secrets_runtime=secrets_runtime,
        author=author, now_override=now_override,
        initial_run_meta=eval_meta, runtime_io=runtime_io,
    )
    res["view"] = "scenario-eval"
    res["case_id"] = case_id
    res["memory_mode"] = memory_mode
    res["current_fp"] = bool(current_fp)
    res["base_rev"] = case["base_rev"]
    res["head_rev"] = case["head_rev"]
    return res
