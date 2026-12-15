"""CLI declarations and dispatch for `richi scenario ...`."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from . import (
    agents, rules, scenario_compose, scenario_eval, scenario_findings, scenario_format, scenario_hooks,
    scenario_http, scenario_registry, scenario_review, scenario_runs, scenario_tasks, scenarios,
)


WRITE_ACTIONS = frozenset({
    "copy", "apply", "run", "link-task", "next", "claim", "release", "report", "answer",
    "skip", "retry", "pause", "resume", "cancel", "baseline", "feedback",
    "fork", "import", "golden", "eval",
})


def _argument_id(value):
    if not isinstance(value, str) or not scenario_format.SCENARIO_ID.fullmatch(value):
        raise argparse.ArgumentTypeError(scenario_format.SCENARIO_ID_HELP)
    return value


def _argument_category(value):
    if isinstance(value, str) and (value == "uncategorized" or scenario_format.CATEGORY_ID.fullmatch(value)):
        return value
    raise argparse.ArgumentTypeError(scenario_format.CATEGORY_ID_HELP + " (or uncategorized)")


def _argument_custom_category(value):
    if not isinstance(value, str) or not scenario_format.CATEGORY_ID.fullmatch(value):
        raise argparse.ArgumentTypeError(scenario_format.CATEGORY_ID_HELP)
    return value


def _argument_agent(value):
    if not agents.valid_id(value):
        raise argparse.ArgumentTypeError(agents.ID_HELP)
    return value


def _argument_hook_format(value):
    if isinstance(value, str) and (value in agents.HOOK_PROTOCOLS or agents.valid_id(value)):
        return value
    raise argparse.ArgumentTypeError(
        "hook protocol (%s) or agent ID" % ", ".join(agents.HOOK_PROTOCOLS)
    )


def _argument_entries(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or not 1 <= int(value) <= scenarios.MAX_LOG:
        raise argparse.ArgumentTypeError("a number from 1 to %d" % scenarios.MAX_LOG)
    return int(value)


_argument_entries.bounds = (1, scenarios.MAX_LOG)


def _argument_continuations(value):
    limit = scenario_hooks.MAX_CONTINUATIONS_LIMIT
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or not 1 <= int(value) <= limit:
        raise argparse.ArgumentTypeError("a number from 1 to %d" % limit)
    return int(value)


_argument_continuations.bounds = (1, scenario_hooks.MAX_CONTINUATIONS_LIMIT)


def _argument_revision(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 10**9:
        raise argparse.ArgumentTypeError("a positive integer revision >= 1")
    return int(value)


def _argument_version(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 10**9:
        raise argparse.ArgumentTypeError("a positive integer version >= 1")
    return int(value)


def add_commands(commands, api):
    known = ", ".join(agents.builtin_ids()) + " or one from skill-sources list"
    parser = commands.add_parser("scenario", help="Plan, run and manage multi-step agent scenarios")
    actions = parser.add_subparsers(dest="action", required=True)

    listing = actions.add_parser("list", help="List stored scenarios of this workspace and built-in templates")
    scope = listing.add_mutually_exclusive_group()
    scope.add_argument("--global", dest="global_scope", action="store_true", help="Only workspace-wide scenarios")
    scope.add_argument("--project", metavar="ID", help="Only scenarios of this registered project")
    listing.add_argument("--category", metavar="ID", type=_argument_category,
                         help="Only scenarios and templates in this category (or uncategorized)")

    tpl_cmd = actions.add_parser("templates", help="List built-in scenario templates shipped with Richi")
    tpl_cmd.add_argument("--category", metavar="ID", type=_argument_category,
                         help="Only built-in templates in this category")

    cat_cmd = actions.add_parser("category", help="List or manage custom scenario categories in this workspace")
    cat_sub = cat_cmd.add_subparsers(dest="category_action", required=True)
    cat_sub.add_parser("list", help="List built-in and custom scenario categories")
    cat_add = cat_sub.add_parser("add", help="Create a custom scenario category in this workspace")
    cat_add.add_argument("category_id", metavar="ID", type=_argument_custom_category, help="Category slug ID")
    cat_add.add_argument("--title", required=True, help="Human-readable category title (1-80 characters)")
    cat_add.add_argument("--description", default="", help="Optional short category description (at most 300 characters)")
    cat_upd = cat_sub.add_parser("update", help="Rename or update a custom scenario category")
    cat_upd.add_argument("category_id", metavar="ID", type=_argument_custom_category, help="Existing custom category ID")
    cat_upd.add_argument("--title", help="Updated category title (1-80 characters)")
    cat_upd.add_argument("--description", help="Updated category description (at most 300 characters)")
    cat_rm = cat_sub.add_parser("remove", help="Remove a custom scenario category from this workspace")
    cat_rm.add_argument("category_id", metavar="ID", type=_argument_custom_category, help="Custom category ID to remove")
    cat_rm.add_argument("--clear-scenarios", action="store_true",
                        help="Also clear category from stored scenarios that reference this ID (bumps version and sha256)")

    show = actions.add_parser("show", help="Show one scenario definition with per-agent skill resolution")
    show.add_argument("id", type=_argument_id, help="Scenario or built-in template ID")
    show_scope = show.add_mutually_exclusive_group()
    show_scope.add_argument("--global", dest="global_scope", action="store_true", help="Read from workspace-wide scope only")
    show_scope.add_argument("--project", metavar="ID", help="Project scope to resolve first")
    show_scope.add_argument("--builtin", action="store_true", help="Read the built-in template even when shadowed")
    show.add_argument("--agent", metavar="ID", type=_argument_agent,
                      help="Agent ID for skill resolution, such as " + known + " (default: detected from shell)")

    copy_cmd = actions.add_parser("copy", help="Copy a built-in template or scenario into workspace or project scope")
    copy_cmd.add_argument("template", type=_argument_id, help="Source template or scenario ID")
    copy_target = copy_cmd.add_mutually_exclusive_group(required=True)
    copy_target.add_argument("--global", dest="global_scope", action="store_true", help="Store in workspace-wide scope")
    copy_target.add_argument("--project", metavar="ID", help="Store in this registered project")
    copy_cmd.add_argument("--id", dest="new_id", type=_argument_id,
                          help="New scenario ID (default: keep the source ID)")

    apply_cmd = actions.add_parser("apply", help="Add, update or remove a stored scenario from one JSON change object")
    apply_cmd.add_argument("--json", required=True, metavar="FILE",
                           help="File with one change object (action: add, update or remove); - reads from stdin")

    plan_cmd = actions.add_parser("plan", help="Preview a scenario run without writing to the store")
    plan_cmd.add_argument("id", type=_argument_id, help="Scenario or built-in template ID")
    plan_cmd.add_argument("--input", dest="inputs", action="append", metavar="KEY=VALUE",
                          help="Input value for the scenario (repeat for multiple inputs)")
    plan_cmd.add_argument("--inputs-json", metavar="FILE",
                          help="JSON object of input values; - reads from stdin")
    plan_cmd.add_argument("--secret-env", dest="secret_envs", action="append", metavar="KEY=ENV_VAR",
                          help="Read a secret input from an environment variable for readiness preview (never stored)")
    plan_cmd.add_argument("--project", metavar="ID", help="Project whose scope to resolve first")
    plan_cmd.add_argument("--agent", metavar="ID", type=_argument_agent,
                          help="Agent ID for skill resolution (default: detected from shell)")

    run_cmd = actions.add_parser("run", help="Start a new run of a scenario and create its run task entry")
    run_cmd.add_argument("id", type=_argument_id, help="Scenario or built-in template ID")
    run_cmd.add_argument("--input", dest="inputs", action="append", metavar="KEY=VALUE",
                         help="Input value for the run (repeat for multiple inputs; secrets are never stored)")
    run_cmd.add_argument("--inputs-json", metavar="FILE",
                         help="JSON object of input values; - reads from stdin")
    run_cmd.add_argument("--secret-env", dest="secret_envs", action="append", metavar="KEY=ENV_VAR",
                         help="Read a secret input from an environment variable (never stored; keeps value out of argv)")
    run_cmd.add_argument("--task", dest="task_id", metavar="ENTRY_ID",
                         help="Optional existing task/entry ID to link this run to in the knowledge graph")
    run_cmd.add_argument("--project", metavar="ID", help="Registered project for this run (default: --project-path project)")
    for action_parser in (plan_cmd, run_cmd):
        action_parser.add_argument("--definition-scope", choices=("project", "global", "builtin"),
                                   help="Choose the exact definition scope independently of --project or --project-path")

    link_cmd = actions.add_parser("link-task", help="Attach a scenario run to a backlog task, create a task for it, or unlink it")
    link_cmd.add_argument("run_id", metavar="RUN", help="Scenario run ID to link or unlink")
    link_target = link_cmd.add_mutually_exclusive_group(required=True)
    link_target.add_argument("--task", dest="task_id", metavar="ENTRY_ID",
                             help="Existing backlog task entry ID to attach this run to")
    link_target.add_argument("--new-task", dest="new_task_title", metavar="TITLE",
                             help="Create a new backlog task with this title and attach the run")
    link_target.add_argument("--clear", action="store_true",
                             help="Detach this run from its currently linked backlog task")
    link_cmd.add_argument("--outcome", dest="new_task_outcome", metavar="TEXT",
                          help="Expected outcome when creating a new task with --new-task")
    link_cmd.add_argument("--project", metavar="ID",
                          help="Registered project for task validation or --new-task creation (default: run or --project-path project)")

    next_cmd = actions.add_parser("next", help="Get the next ready step of a run (and optionally claim it)")
    next_cmd.add_argument("run_id", metavar="RUN", help="Run ID from scenario run or scenario runs")
    next_cmd.add_argument("--claim", action="store_true", help="Claim the returned agent step with a 30-minute lease")
    next_cmd.add_argument("--step", dest="step_key", metavar="STEP",
                          help="Inspect or claim one specific actionable step (useful for parallel fan-out)")
    next_cmd.add_argument("--agent", metavar="ID", type=_argument_agent,
                          help="Agent ID filtering pinned steps and skills (default: detected from shell)")
    next_cmd.add_argument("--secret", dest="secrets", action="append", metavar="KEY=VALUE",
                          help="Runtime-only secret input for rendering this step (never stored)")
    next_cmd.add_argument("--secret-env", dest="secret_envs", action="append", metavar="KEY=ENV_VAR",
                          help="Read runtime-only secret input from an environment variable (keeps value out of argv)")
    next_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                          help="Require the run's current revision to equal N (optimistic concurrency)")

    claim_cmd = actions.add_parser("claim", help="Claim a specific ready agent step and return its rendered payload")
    claim_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    claim_cmd.add_argument("step_key", metavar="STEP", help="Step key, such as angle.0 or merge")
    claim_cmd.add_argument("--agent", metavar="ID", type=_argument_agent, help="Agent ID (default: detected from shell)")
    claim_cmd.add_argument("--secret", dest="secrets", action="append", metavar="KEY=VALUE",
                           help="Runtime-only secret input for rendering this step (never stored)")
    claim_cmd.add_argument("--secret-env", dest="secret_envs", action="append", metavar="KEY=ENV_VAR",
                           help="Read runtime-only secret input from an environment variable (keeps value out of argv)")
    claim_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                           help="Require the run's current revision to equal N (optimistic concurrency)")

    release_cmd = actions.add_parser("release", help="Release a step lease held by this chat")
    release_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    release_cmd.add_argument("step_key", metavar="STEP", help="Claimed step key to release")
    release_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                             help="Require the run's current revision to equal N (optimistic concurrency)")

    report_cmd = actions.add_parser("report", help="Submit a step result JSON and validate it against outputs and checks")
    report_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    report_cmd.add_argument("step_key", metavar="STEP", help="Claimed step key to report")
    report_cmd.add_argument("--json", required=True, metavar="FILE",
                            help="JSON report with status, summary and any required checkpoint, data, files or evidence. Use - for stdin")
    report_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                            help="Require the run's current revision to equal N (optimistic concurrency)")
    report_cmd.add_argument("--fail-on-reject", action="store_true",
                            help="Exit with code 1 (after committing rejection telemetry) when report validation fails")

    answer_cmd = actions.add_parser("answer", help="Record the human's answer to a waiting gate or checklist step")
    answer_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    answer_cmd.add_argument("step_key", metavar="STEP", help="Waiting gate or checklist step key")
    answer_cmd.add_argument("value", help="Chosen option or answer value from the chat")
    answer_cmd.add_argument("--comment", help="Optional human comment stored with the answer")
    answer_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                            help="Require the run's current revision to equal N (optimistic concurrency)")

    skip_cmd = actions.add_parser("skip", help="Skip a step with a recorded reason")
    skip_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    skip_cmd.add_argument("step_key", metavar="STEP", help="Step key to skip")
    skip_cmd.add_argument("--reason", required=True, help="Why this step was skipped")
    skip_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                          help="Require the run's current revision to equal N (optimistic concurrency)")

    retry_cmd = actions.add_parser("retry", help="Retry a failed or blocked step")
    retry_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    retry_cmd.add_argument("step_key", nargs="?", metavar="STEP",
                           help="Failed or blocked step key (default: first failed/blocked step)")
    retry_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                           help="Require the run's current revision to equal N (optimistic concurrency)")

    pause_cmd = actions.add_parser("pause", help="Pause an active scenario run")
    pause_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    pause_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                           help="Require the run's current revision to equal N (optimistic concurrency)")

    resume_cmd = actions.add_parser("resume", help="Resume a paused scenario run")
    resume_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    resume_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                            help="Require the run's current revision to equal N (optimistic concurrency)")

    cancel_cmd = actions.add_parser("cancel", help="Cancel an active scenario run")
    cancel_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    cancel_cmd.add_argument("--expected-revision", type=_argument_revision, metavar="N",
                            help="Require the run's current revision to equal N (optimistic concurrency)")

    status_cmd = actions.add_parser("status", help="Show the full status and steps of one scenario run")
    status_cmd.add_argument("run_id", metavar="RUN", help="Run ID")
    detail = status_cmd.add_mutually_exclusive_group()
    detail.add_argument("--findings", action="store_true",
                        help="Include deduplicated review findings with canonical finding_id and current feedback")
    detail.add_argument("--step", dest="step_key", metavar="STEP",
                        help="Show the stored data, artifacts and attempt status for one exact step key")

    runs_cmd = actions.add_parser("runs", help="List scenario runs in this workspace")
    runs_cmd.add_argument("--active", action="store_true", help="Only running, waiting or paused runs")
    chat_group = runs_cmd.add_mutually_exclusive_group()
    chat_group.add_argument("--chat", dest="filter_chat", metavar="ID", help="Only runs created or claimed by this chat")
    chat_group.add_argument("--mine", action="store_true", help="Only runs belonging to the current chat identity")
    runs_cmd.add_argument("--project", metavar="ID", help="Only runs of this registered project")
    runs_cmd.add_argument("--scenario", metavar="ID", type=_argument_id, help="Only runs of this scenario ID")
    runs_task_group = runs_cmd.add_mutually_exclusive_group()
    runs_task_group.add_argument("--task", dest="task_id", metavar="ENTRY_ID", help="Only runs linked to this backlog task")
    runs_task_group.add_argument("--unlinked", action="store_true", help="Only non-eval runs not yet linked to any backlog task")
    runs_cmd.add_argument("--limit", type=api.limit, default=20, help="Maximum runs to list, 1-200 (default: %(default)s)")

    log_cmd = actions.add_parser("log", help="Show the unified scenario journal of definition changes and run events")
    log_cmd.add_argument("--id", dest="scenario_id", type=_argument_id, help="Only events for this scenario ID")
    log_cmd.add_argument("--run", dest="run_id", metavar="RUN", help="Only events for this run ID")
    log_cmd.add_argument("--entries", metavar="N", type=_argument_entries, default=20,
                         help="How many latest events to show, 1-%d (default: %%(default)s)" % scenarios.MAX_LOG)
    log_changes = log_cmd.add_mutually_exclusive_group()
    log_changes.add_argument("--clear", action="store_true", help="Clear matching journal events, preserving active runs")
    log_changes.add_argument("--ttl-hours", type=int, metavar="HOURS",
                             help="Set workspace journal retention in hours (0 disables expiry, maximum 8760)")
    log_cmd.add_argument("--older-than-hours", type=int, metavar="HOURS",
                         help="With --clear, remove events older than this many hours")

    hook_cmd = actions.add_parser("hook", help="Handle an agent lifecycle hook (session-start, stop, pre-compact)")
    hook_cmd.add_argument("hook_event", choices=("session-start", "stop", "pre-compact"), metavar="EVENT",
                          help="Lifecycle event: session-start, stop or pre-compact")
    hook_cmd.add_argument("--agent", metavar="ID", type=_argument_agent,
                          help="Agent ID, such as " + known + " (default: detected from shell)")
    hook_cmd.add_argument("--project", metavar="ID", help="Project scope filter (default: --project-path project)")
    hook_cmd.add_argument("--format", dest="hook_format", type=_argument_hook_format, metavar="PROTO",
                          default="richi",
                          help="Output JSON protocol (%s) or agent ID (default: %%(default)s)" % ", ".join(agents.HOOK_PROTOCOLS))
    hook_cmd.add_argument("--max-continuations", type=_argument_continuations, default=scenario_hooks.DEFAULT_MAX_CONTINUATIONS,
                          metavar="N", help="Maximum automatic Stop continuations per claimed step, 1-20 (default: %(default)s)")

    base_cmd = actions.add_parser("baseline", help="Pin or clear a completed run as the baseline for compare steps")
    base_cmd.add_argument("run_id", metavar="RUN", help="Completed run ID to pin or unpin as baseline")
    base_cmd.add_argument("--clear", action="store_true", help="Clear the pinned baseline for this run's scenario and project")

    stats_cmd = actions.add_parser("stats", help="Show execution statistics across runs, scenarios and steps")
    stats_cmd.add_argument("--scenario", metavar="ID", type=_argument_id, help="Filter metrics to one scenario ID")
    stats_cmd.add_argument("--project", metavar="ID", help="Filter metrics to one registered project")
    stats_cmd.add_argument("--version", type=_argument_version, metavar="N", help="Filter metrics to one scenario version")
    stats_cmd.add_argument("--last", dest="last_n", type=api.limit, metavar="N",
                           help="Analyze only the latest N matching runs (1-200)")
    stats_cmd.add_argument("--kind", dest="run_kind", choices=("prod", "eval", "fork", "all"), default="prod",
                           help="Which run kinds to include (default: prod)")

    actions.add_parser("catalog", help="Describe active platform capabilities, step blocks, checks and domain views")

    revhub_cmd = actions.add_parser("review-hub", help="Inspect Review Hub signal KPIs, deduplicated findings inbox and false-positive patterns")
    revhub_cmd.add_argument("--project", metavar="ID", help="Filter findings and metrics to one registered project")
    revhub_cmd.add_argument("--limit", type=api.limit, default=30,
                            help="Maximum recent review prod runs to analyze, 1-200 (default: %(default)s)")

    fb_cmd = actions.add_parser("feedback", help="Record finding verdicts, resolutions and scoped false-positive patterns for a run")
    fb_cmd.add_argument("run_id", metavar="RUN", help="Scenario run ID containing the reviewed findings")
    fb_cmd.add_argument("--finding", metavar="ID", help="Finding ID (for example f:123456abcdef) for single-item feedback")
    fb_cmd.add_argument("--verdict", choices=scenario_review.VERDICTS, metavar="VERDICT",
                        help="Quality verdict: actionable_bug, valid_nit or false_positive")
    fb_cmd.add_argument("--resolution", choices=scenario_review.RESOLUTIONS, metavar="STATE",
                        help="Lifecycle resolution: open, fixed, wont_fix or unreviewed_dismissed")
    fb_cmd.add_argument("--note", metavar="TEXT",
                        help="Optional short rationale or fix note (<= 1000 chars; <= 500 single-line with --remember-pattern)")
    fb_cmd.add_argument("--remember-pattern", action="store_true",
                        help="Store a scoped confirmed false-positive fact entry (requires --verdict false_positive on a prod run)")
    fb_cmd.add_argument("--scope-path", dest="scope_paths", action="append", metavar="PATH",
                        help="Relative repo path prefix where the false-positive pattern applies (1-10; required with --remember-pattern)")
    fb_cmd.add_argument("--safety-condition", metavar="TEXT",
                        help="Condition proving the code is safe (10-500 chars; required with --remember-pattern)")
    fb_cmd.add_argument("--rev", metavar="REV", help="Optional Git revision where the false-positive pattern was verified")
    fb_cmd.add_argument("--title", metavar="TEXT", help="Optional custom title for the promoted false-positive fact entry")
    fb_cmd.add_argument("--batch", metavar="FILE",
                        help="Read a JSON array (or object with items) of feedback records from FILE or '-' for stdin")

    fork_cmd = actions.add_parser("fork", help="Fork a run from one step, keeping compatible completed upstream steps")
    fork_cmd.add_argument("run_id", metavar="RUN", help="Source scenario run ID to fork")
    fork_cmd.add_argument("--from", dest="from_step", required=True, metavar="STEP",
                          help="Step ID to recompute along with all its downstream descendants")
    fork_cmd.add_argument("--use-latest", action="store_true",
                          help="Use the latest saved scenario definition instead of the source run's frozen snapshot")
    fork_cmd.add_argument("--dry-run", action="store_true",
                          help="Preview which steps stay frozen and which will recompute without writing")

    exp_cmd = actions.add_parser("export", help="Export a scenario definition as portable JSON with SHA-256 and security summary")
    exp_cmd.add_argument("id", type=_argument_id, help="Scenario or built-in template ID to export")
    exp_scope = exp_cmd.add_mutually_exclusive_group()
    exp_scope.add_argument("--global", dest="global_scope", action="store_true", help="Export from workspace-wide scope only")
    exp_scope.add_argument("--project", metavar="ID", help="Project scope to resolve first")
    exp_scope.add_argument("--builtin", action="store_true", help="Export the built-in template")
    exp_cmd.add_argument("--out", metavar="FILE", help="Write portable scenario JSON directly to FILE")
    exp_cmd.add_argument("--force", action="store_true", help="Overwrite an existing regular --out file (symlinks are still refused)")

    imp_cmd = actions.add_parser("import", help="Import a scenario JSON file with SHA-256 trust bound to project or global scope")
    imp_cmd.add_argument("file", metavar="FILE", help="Scenario JSON file path (or '-' for stdin)")
    imp_scope = imp_cmd.add_mutually_exclusive_group()
    imp_scope.add_argument("--global", dest="global_scope", action="store_true", help="Import into workspace-wide scope")
    imp_scope.add_argument("--project", metavar="ID", help="Import into this registered project (default: --project-path)")
    imp_cmd.add_argument("--trust-sha256", metavar="HEX",
                         help="Full 64-character SHA-256 digest approving all executable, prompt, memory and input surfaces")
    imp_cmd.add_argument("--replace", action="store_true", help="Update an existing scenario with the same ID")
    imp_cmd.add_argument("--inspect", action="store_true",
                         help="Preview canonical SHA-256, trust state and security summary without writing to the store")

    gold_cmd = actions.add_parser("golden", help="Manage fixed-commit golden bug cases for CLI scenario evaluation")
    gold_sub = gold_cmd.add_subparsers(dest="golden_action", required=True)
    gold_add = gold_sub.add_parser("add", help="Add or update a golden bug case from JSON")
    gold_add.add_argument("--json", required=True, metavar="FILE", help="Golden case JSON file path or '-' for stdin")
    gold_add_scope = gold_add.add_mutually_exclusive_group()
    gold_add_scope.add_argument("--project", metavar="ID", help="Store golden case in this registered project")
    gold_add_scope.add_argument("--global", dest="global_scope", action="store_true", help="Store golden case in workspace-wide scope")
    gold_list = gold_sub.add_parser("list", help="List stored golden bug cases")
    gold_list_scope = gold_list.add_mutually_exclusive_group()
    gold_list_scope.add_argument("--project", metavar="ID", help="Filter golden cases to one registered project")
    gold_list_scope.add_argument("--global", dest="global_scope", action="store_true", help="Filter golden cases to workspace-wide scope")
    gold_rm = gold_sub.add_parser("remove", help="Remove a stored golden bug case")
    gold_rm.add_argument("case_id", metavar="ID", type=_argument_id, help="Golden case ID to remove")
    gold_rm_scope = gold_rm.add_mutually_exclusive_group()
    gold_rm_scope.add_argument("--project", metavar="ID", help="Remove golden case belonging to this registered project")
    gold_rm_scope.add_argument("--global", dest="global_scope", action="store_true", help="Remove a workspace-wide golden case")

    eval_cmd = actions.add_parser("eval", help="Run or score a scenario on a fixed-commit golden bug case")
    eval_cmd.add_argument("id", nargs="?", type=_argument_id,
                          help="Scenario ID to evaluate (optional with --score; verified when passed)")
    eval_cmd.add_argument("--case", dest="case_id", required=True, metavar="ID", type=_argument_id,
                          help="Golden case ID to evaluate against")
    eval_cmd.add_argument("--memory-mode", choices=scenario_eval.MEMORY_MODES, default="clean", metavar="MODE",
                          help="Memory isolation: clean (default), as_of_commit or with_fp_only")
    eval_cmd.add_argument("--current-fp", action="store_true",
                          help="Include false-positive patterns updated after commit_time (requires as_of_commit or with_fp_only)")
    eval_cmd.add_argument("--score", dest="score_run", metavar="RUN",
                          help="Score an eval run against the current golden case labels")
    eval_cmd.add_argument("--compare-run", metavar="PREV",
                          help="Compare --score RUN with another eval of the same golden case and Git revisions")
    eval_scope = eval_cmd.add_mutually_exclusive_group()
    eval_scope.add_argument("--project", metavar="ID", help="Project ID override (default: golden case or --project-path)")
    eval_scope.add_argument("--global", dest="global_scope", action="store_true",
                            help="Select the workspace-wide golden case when multiple scopes share --case ID")
    eval_cmd.add_argument("--input", dest="inputs", action="append", metavar="KEY=VALUE",
                          help="Optional scenario input override when starting an eval run (repeatable)")
    eval_cmd.add_argument("--inputs-json", metavar="FILE",
                          help="Optional JSON object of scenario inputs when starting an eval run; - reads stdin")
    eval_cmd.add_argument("--secret-env", dest="secret_envs", action="append", metavar="KEY=ENV_VAR",
                          help="Read a secret input from an environment variable when starting an eval run (never stored)")


def writes(args):
    if args.command != "scenario":
        return False
    if args.action == "log":
        return args.clear or args.ttl_hours is not None
    if args.action == "hook":
        return getattr(args, "hook_event", None) == "stop"
    if args.action == "fork":
        return not bool(getattr(args, "dry_run", False))
    if args.action == "import":
        return not bool(getattr(args, "inspect", False))
    if args.action == "golden":
        return getattr(args, "golden_action", None) != "list"
    if args.action == "category":
        return getattr(args, "category_action", None) != "list"
    if args.action == "eval":
        return getattr(args, "score_run", None) is None
    return args.action in WRITE_ACTIONS


def _validate_feedback_args(args, api):
    if getattr(args, "batch", None) is not None:
        if not isinstance(args.batch, str) or not args.batch.strip():
            err = api.MemoryError("--batch requires a nonempty file path or '-'")
            err.code = "usage_error"
            raise err
        conflicting = [
            flag for flag, val in (
                ("--finding", args.finding),
                ("--verdict", args.verdict),
                ("--resolution", args.resolution),
                ("--note", args.note),
                ("--remember-pattern", args.remember_pattern),
                ("--scope-path", args.scope_paths),
                ("--safety-condition", args.safety_condition),
                ("--rev", args.rev),
                ("--title", args.title),
            )
            if val is not None and val is not False
        ]
        if conflicting:
            err = api.MemoryError("--batch cannot be combined with " + ", ".join(conflicting))
            err.code = "usage_error"
            raise err
        return
    if not args.finding:
        err = api.MemoryError("Pass --finding ID (or --batch FILE/-)")
        err.code = "usage_error"
        raise err
    if not args.remember_pattern:
        pat_flags = [
            flag for flag, val in (
                ("--scope-path", args.scope_paths),
                ("--safety-condition", args.safety_condition),
                ("--rev", args.rev),
                ("--title", args.title),
            )
            if val is not None
        ]
        if pat_flags:
            err = api.MemoryError(", ".join(pat_flags) + " require --remember-pattern")
            err.code = "usage_error"
            raise err


def _validate_eval_args(args, api):
    if getattr(args, "score_run", None) is not None:
        if not args.score_run.strip():
            err = api.MemoryError("--score requires a nonempty run ID")
            err.code = "usage_error"
            raise err
        if args.compare_run is not None and not args.compare_run.strip():
            err = api.MemoryError("--compare-run requires a nonempty run ID")
            err.code = "usage_error"
            raise err
        extra_start_flags = [
            flag for flag, val in (
                ("--input", args.inputs),
                ("--inputs-json", args.inputs_json),
                ("--secret-env", getattr(args, "secret_envs", None)),
                ("--current-fp", bool(getattr(args, "current_fp", False)) or None),
            )
            if val is not None
        ]
        if extra_start_flags:
            err = api.MemoryError(", ".join(extra_start_flags) + " cannot be used with --score")
            err.code = "usage_error"
            raise err
        return
    if args.compare_run is not None:
        err = api.MemoryError("--compare-run requires --score RUN")
        err.code = "usage_error"
        raise err
    if getattr(args, "current_fp", False) and getattr(args, "memory_mode", "clean") == "clean":
        err = api.MemoryError("--current-fp requires --memory-mode as_of_commit or with_fp_only (cannot be used with clean)")
        err.code = "usage_error"
        raise err
    if not args.id:
        err = api.MemoryError("Pass a scenario ID to start an eval run, or pass --score RUN")
        err.code = "usage_error"
        raise err
    if getattr(args, "inputs_json", None) is not None and not str(args.inputs_json).strip():
        err = api.MemoryError("--inputs-json requires a nonempty file path or '-'")
        err.code = "usage_error"
        raise err


def read_request(args, api):
    """Read any file/stdin JSON payload BEFORE acquiring a SQLite write lock."""
    if args.command != "scenario":
        return None
    if args.action == "apply":
        return scenarios.read_json_input(args.json, api, limit=scenarios.MAX_CHANGE)
    if args.action == "report":
        return scenarios.read_json_input(args.json, api, limit=scenario_runs.MAX_REPORT_BYTES)
    if args.action == "eval":
        _validate_eval_args(args, api)
        if getattr(args, "score_run", None) is None and getattr(args, "inputs_json", None) is not None:
            return scenarios.read_json_input(args.inputs_json, api, limit=scenarios.MAX_CHANGE)
        return None
    if args.action in ("plan", "run") and getattr(args, "inputs_json", None) is not None:
        if not str(args.inputs_json).strip():
            err = api.MemoryError("--inputs-json requires a nonempty file path or '-'")
            err.code = "usage_error"
            raise err
        return scenarios.read_json_input(args.inputs_json, api, limit=scenarios.MAX_CHANGE)
    if args.action == "feedback":
        _validate_feedback_args(args, api)
        if getattr(args, "batch", None) is not None:
            batch = scenarios.read_json_input(args.batch, api, limit=scenario_review.MAX_FEEDBACK_BYTES, allow_list=True)
            items = batch.get("items") if isinstance(batch, dict) else batch
            if not isinstance(items, list):
                raise scenario_runs._failure(api, "--batch JSON must be a list of items or an object with 'items'", "invalid_input")
            return items
        item = {"finding_id": args.finding}
        for field in ("verdict", "resolution", "note"):
            value = getattr(args, field)
            if value is not None:
                item[field] = value
        if args.remember_pattern:
            item.update(remember_pattern=True, scope_paths=args.scope_paths or [], safety_condition=args.safety_condition)
            if args.rev:
                item["created_rev"] = args.rev
            if args.title:
                item["title"] = args.title
        return [item]
    if args.action == "import":
        if getattr(args, "inspect", False) and (getattr(args, "trust_sha256", None) is not None or getattr(args, "replace", False)):
            err = api.MemoryError("--inspect cannot be combined with --trust-sha256 or --replace")
            err.code = "usage_error"
            raise err
        return scenarios.read_json_input(args.file, api, limit=scenario_format.MAX_BYTES * 2)
    if args.action == "golden" and getattr(args, "golden_action", None) == "add":
        return scenarios.read_json_input(args.json, api, limit=scenario_eval.MAX_GOLDEN_BYTES)
    return None


def _preflight_runtime_io(conn, args, api, *, request=None, project_path=None, database=None, author=None):
    """Precompute semantic embeddings, Git diffs and FP commit ancestry outside SQLite write transactions (`B-02`, `B-05`)."""
    action = args.action
    if action == "eval" and getattr(args, "score_run", None) is not None:
        return None
    if action == "fork" and bool(getattr(args, "dry_run", False)):
        return None
    if action not in ("run", "eval", "fork", "next", "claim", "report", "answer", "skip", "retry", "resume"):
        return None
    runtime_io = {"preflighted": True, "query_vectors_cache": {}, "brief_git_io": None}
    if not scenario_registry.has_scenario_tables(conn):
        return runtime_io

    from types import SimpleNamespace
    from . import scenario_findings, scenario_steps, templating

    at_dt = scenario_runs._now_dt(api)
    at_iso = scenario_runs._format_iso(at_dt)
    active_agent = getattr(args, "agent", None) or (author.agent if author is not None else None)

    needs_brief_diff = False
    needs_brief_git_spec = False
    needs_fp_ancestry = False
    sem_settings = None
    fp_revs = []
    project_id = None
    repo_root = None
    effective_root = None
    redacted_inputs = {}
    run_meta = {}
    definition = None
    sim_run_row = None
    base_sim_steps = None
    sim_secrets = None
    as_of_dt = None

    try:
        with api.transaction(conn, write=False):
            checked_project = None
            if project_path is not None:
                try:
                    checked_project, effective_root = api.match_project_checkout(
                        conn, project_path, expected_id=getattr(args, "project", None)
                    )
                except api.MemoryError:
                    return runtime_io

            if action == "run":
                project_id = args.project if args.project is not None else checked_project
                rec = scenarios.resolve(conn, args.id, project_id, scope=args.definition_scope)
                if rec is None:
                    return runtime_io
                definition = scenarios.expand(conn, rec["definition"], project_id=project_id, parent_scope=rec["scope"])
                provided = scenarios.parse_input_options(definition, args.inputs, request)
                raw_sec = _parse_secrets(None, api, getattr(args, "secret_envs", None))
                if raw_sec:
                    sim_secrets = scenario_runs._validate_runtime_secrets(raw_sec, definition, api)
                    provided.update(sim_secrets)
                _, redacted_inputs, missing, _ = scenarios.resolve_inputs(definition, provided)
                if missing:
                    return runtime_io
                new_id = scenario_runs._next_run_id(conn, rec["id"], at_dt)
                runtime_io["new_run_id"] = new_id
                run_meta = {"kind": "prod"}
                raw_tid = getattr(args, "task_id", None)
                sim_run_row = {
                    "id": new_id,
                    "scenario_id": rec["id"],
                    "scenario_version": rec["version"],
                    "project_id": project_id,
                    "run_kind": "prod",
                    "parent_run_id": None,
                    "fork_from": None,
                    "user_task_id": raw_tid.strip() if isinstance(raw_tid, str) else raw_tid,
                    "task_entry_id": "task:scenario-" + new_id,
                    "inputs_json": json.dumps(redacted_inputs, ensure_ascii=False, separators=(",", ":")),
                    "meta_json": "{}",
                    "status": "running",
                }
                base_sim_steps = [
                    {
                        "step_key": s["id"], "step_id": s["id"], "position": idx,
                        "matrix_index": None, "matrix_json": None, "type": s["type"],
                        "status": "pending", "executor_role": scenario_format.executor(s)[0],
                        "executor_agent": scenario_format.executor(s)[1],
                        "result_json": None, "reason": None, "lease_until": None,
                        "claimed_by_chat": None, "finished_at": None,
                    }
                    for idx, s in enumerate(definition["steps"])
                ]
            elif action == "eval":
                global_sc = bool(getattr(args, "global_scope", False))
                lookup_proj = None if global_sc else (args.project if args.project is not None else checked_project)
                case = scenario_eval.golden_get(conn, api, args.case_id, project_id=lookup_proj, global_scope=global_sc)
                project_id = args.project or case.get("project_id") or checked_project
                rec = scenarios.resolve(conn, args.id, project_id)
                if rec is None:
                    return runtime_io
                definition = scenarios.expand(conn, rec["definition"], project_id=project_id,
                                              parent_scope=rec["scope"], eval_case=case)
                provided = scenarios.parse_input_options(definition, args.inputs, request)
                eval_inputs = scenario_eval.bind_eval_inputs(definition, case, provided)
                raw_sec = _parse_secrets(None, api, getattr(args, "secret_envs", None))
                if raw_sec:
                    sim_secrets = scenario_runs._validate_runtime_secrets(raw_sec, definition, api)
                    eval_inputs.update(sim_secrets)
                _, redacted_inputs, missing, _ = scenarios.resolve_inputs(definition, eval_inputs)
                if missing:
                    return runtime_io
                new_id = scenario_runs._next_run_id(conn, rec["id"], at_dt)
                runtime_io["new_run_id"] = new_id
                run_meta = {
                    "kind": "eval",
                    "case_id": args.case_id,
                    "memory_mode": args.memory_mode,
                    "current_fp": bool(getattr(args, "current_fp", False)),
                    "base_rev": case["base_rev"],
                    "head_rev": case["head_rev"],
                    "commit_time": case.get("commit_time"),
                }
                rk_s, pr_s, ff_s, ut_s, mj_s = scenario_runs.split_run_meta(run_meta)
                sim_run_row = {
                    "id": new_id,
                    "scenario_id": rec["id"],
                    "scenario_version": rec["version"],
                    "project_id": project_id,
                    "run_kind": rk_s,
                    "parent_run_id": pr_s,
                    "fork_from": ff_s,
                    "user_task_id": ut_s,
                    "task_entry_id": None,
                    "inputs_json": json.dumps(redacted_inputs, ensure_ascii=False, separators=(",", ":")),
                    "meta_json": mj_s,
                    "status": "running",
                }
                base_sim_steps = [
                    {
                        "step_key": s["id"], "step_id": s["id"], "position": idx,
                        "matrix_index": None, "matrix_json": None, "type": s["type"],
                        "status": "pending", "executor_role": scenario_format.executor(s)[0],
                        "executor_agent": scenario_format.executor(s)[1],
                        "result_json": None, "reason": None, "lease_until": None,
                        "claimed_by_chat": None, "finished_at": None,
                    }
                    for idx, s in enumerate(definition["steps"])
                ]
            elif action == "fork":
                src_row = scenario_runs._load_run(conn, args.run_id, api)
                src_steps = scenario_runs._load_steps(conn, args.run_id)
                src_def = json.loads(src_row["definition_json"])
                src_meta = scenario_runs.decode_run_meta(src_row)
                project_id = src_row["project_id"]
                scn_ver = src_row["scenario_version"]
                if args.use_latest:
                    resolved = scenarios.resolve(conn, src_row["scenario_id"], project_id,
                                                 scope=src_meta.get("definition_scope"))
                    if resolved is None:
                        return runtime_io
                    definition = scenarios.expand(
                        conn, resolved["definition"], project_id=project_id, parent_scope=resolved["scope"],
                        eval_case=src_meta if src_row["run_kind"] == "eval" else None,
                    )
                    scn_ver = resolved["version"]
                    stored_in = json.loads(src_row["inputs_json"] or "{}")
                    old_specs = src_def.get("inputs") or {}
                    new_specs = definition.get("inputs") or {}
                    cleaned = {
                        k: v for k, v in (stored_in.items() if isinstance(stored_in, dict) else ())
                        if (isinstance(old_specs.get(k), dict) and old_specs[k].get("type") == "secret")
                        == (isinstance(new_specs.get(k), dict) and new_specs[k].get("type") == "secret")
                    }
                    if src_row["run_kind"] == "eval":
                        cleaned = scenario_eval.bind_fork_eval_inputs(definition, src_meta, cleaned)
                    _, redacted_inputs, missing, _ = scenarios.resolve_inputs(definition, cleaned)
                    if missing:
                        return runtime_io
                else:
                    definition = src_def
                    redacted_inputs = json.loads(src_row["inputs_json"] or "{}")
                src_by_sid, recompute_ids = scenario_eval.fork_partition(
                    definition, src_def, src_steps, src_row, args.from_step, api,
                    fork_inputs=(stored_in, redacted_inputs, resolved["scope"]) if args.use_latest else None,
                )
                frozen = [s["id"] for s in definition["steps"] if s["id"] not in recompute_ids]
                if frozen and src_row["run_kind"] == "eval":
                    scenario_eval.validate_stored_eval_inputs(src_row, src_def, src_meta, api)
                run_meta = scenario_eval.build_fork_run_meta(
                    src_row, src_meta, src_def, src_steps, definition, args.from_step, frozen,
                    use_latest=args.use_latest,
                )
                new_id = scenario_runs._next_run_id(conn, src_row["scenario_id"], at_dt)
                runtime_io["new_run_id"] = new_id
                rk_s, pr_s, ff_s, ut_s, mj_s = scenario_runs.split_run_meta(run_meta)
                sim_run_row = {
                    "id": new_id,
                    "scenario_id": src_row["scenario_id"],
                    "scenario_version": scn_ver,
                    "project_id": project_id,
                    "run_kind": rk_s,
                    "parent_run_id": pr_s,
                    "fork_from": ff_s,
                    "user_task_id": ut_s,
                    "task_entry_id": None,
                    "inputs_json": json.dumps(redacted_inputs, ensure_ascii=False, separators=(",", ":")),
                    "meta_json": mj_s,
                    "status": "running",
                }
                base_sim_steps = []
                for idx, s in enumerate(definition["steps"]):
                    sid = s["id"]
                    if sid not in recompute_ids:
                        for sr in src_by_sid[sid]:
                            cp = dict(sr)
                            cp["position"] = idx
                            base_sim_steps.append(cp)
                    else:
                        role, pinned = scenario_format.executor(s)
                        base_sim_steps.append({
                            "step_key": sid, "step_id": sid, "position": idx,
                            "matrix_index": None, "matrix_json": None, "type": s["type"],
                            "status": "pending", "executor_role": role, "executor_agent": pinned,
                            "result_json": None, "reason": None, "lease_until": None,
                            "claimed_by_chat": None, "finished_at": None,
                        })
            else:
                rrow = conn.execute("SELECT * FROM scenario_runs WHERE id = ?", (args.run_id,)).fetchone()
                if rrow is None:
                    return runtime_io
                sim_run_row = dict(rrow)
                if action != "resume" and sim_run_row["status"] in ("paused", "cancelled", "done"):
                    return runtime_io
                if action == "resume" and sim_run_row["status"] != "paused":
                    return runtime_io
                raw_sec = _parse_secrets(getattr(args, "secrets", None), api, getattr(args, "secret_envs", None))
                project_id = sim_run_row["project_id"]
                definition = json.loads(sim_run_row["definition_json"])
                if raw_sec:
                    sim_secrets = scenario_runs._validate_runtime_secrets(raw_sec, definition, api)
                redacted_inputs = json.loads(sim_run_row["inputs_json"] or "{}")
                run_meta = scenario_runs.decode_run_meta(sim_run_row)
                base_sim_steps = [dict(r) for r in scenario_runs._load_steps(conn, args.run_id)]
                for srow in base_sim_steps:
                    if srow["status"] == "claimed" and srow.get("lease_until"):
                        lu = scenario_runs._parse_iso(srow["lease_until"])
                        if lu is not None and lu <= at_dt:
                            srow["status"] = "ready"
                            srow["lease_until"] = None
                by_def_overlay = {s["id"]: s for s in definition["steps"]}
                if action == "report" and isinstance(request, dict) and request.get("status") in ("done", "failed"):
                    trow = next((r for r in base_sim_steps if r["step_key"] == args.step_key), None)
                    if trow is not None and trow["status"] == "claimed":
                        artifacts, reasons = scenario_runs.normalize_report_artifacts(conn, request, sim_run_row)
                        if reasons:
                            return runtime_io
                        trow["status"] = request["status"]
                        trow["reason"] = str(request.get("reason") or "") if request["status"] == "failed" else None
                        sim_rep = dict(
                            request,
                            summary=request.get("summary") if isinstance(request.get("summary"), str) else "",
                            data=request.get("data") if isinstance(request.get("data"), dict) else {},
                            files=request.get("files") if isinstance(request.get("files"), list) else [],
                            evidence=request.get("evidence") if isinstance(request.get("evidence"), list) else [],
                            artifacts=artifacts,
                        )
                        trow["result_json"] = json.dumps(
                            scenario_runs._stored_report(sim_rep, author or rules.Author(None, active_agent)),
                            ensure_ascii=False, separators=(",", ":"),
                        )
                        trow["finished_at"] = at_iso
                elif action == "answer":
                    trow = next((r for r in base_sim_steps if r["step_key"] == args.step_key), None)
                    if trow is not None and trow["status"] == "waiting_human":
                        tspec = by_def_overlay.get(trow["step_id"]) or {}
                        if tspec.get("type") == "gate":
                            val = str(args.value or "")
                            cmt = args.comment or ""
                            trow["status"] = "done"
                            trow["result_json"] = json.dumps({
                                "status": "done", "answer": val, "comment": cmt,
                                "summary": val + (": " + cmt if cmt else ""),
                            }, ensure_ascii=False, separators=(",", ":"))
                            trow["finished_at"] = at_iso
                        elif tspec.get("type") == "checklist":
                            items = (tspec.get("params") or {}).get("items") or []
                            pre_ctx = scenario_runs._context(
                                sim_run_row, base_sim_steps, definition,
                                project_path=effective_root, agent=active_agent,
                                now_dt=at_dt, secrets_runtime=sim_secrets,
                            )
                            if trow.get("matrix_json"):
                                pre_ctx = dict(pre_ctx, matrix=json.loads(trow["matrix_json"]))
                            checked = scenario_runs._parse_checklist_answer(str(args.value or ""), items, pre_ctx, api)
                            trow["status"] = "done"
                            trow["result_json"] = json.dumps({
                                "status": "done", "checked": checked,
                                "summary": "checked %d/%d" % (len(checked), len(items)),
                            }, ensure_ascii=False, separators=(",", ":"))
                            trow["finished_at"] = at_iso
                elif action == "skip":
                    trow = next((r for r in base_sim_steps if r["step_key"] == args.step_key), None)
                    if trow is not None and trow["status"] not in ("pending", "done", "skipped"):
                        trow["status"] = "skipped"
                        trow["result_json"] = None
                        trow["reason"] = str(args.reason or "").strip()
                        trow["finished_at"] = at_iso
                        skips = list(run_meta.get("manual_skips") or ())
                        if args.step_key not in skips:
                            skips.append(args.step_key)
                        run_meta["manual_skips"] = skips
                        sim_run_row["meta_json"] = scenario_runs.split_run_meta(run_meta)[4]
                elif action == "retry":
                    anc_retry = scenario_format.ancestors(definition)
                    if args.step_key is None:
                        def _has_ds(cand):
                            return any(
                                cand["step_id"] in anc_retry.get(o["step_id"], set()) and o["status"] != "pending"
                                for o in base_sim_steps
                            )
                        trow = (
                            next((r for r in base_sim_steps if r["status"] == "failed" and not by_def_overlay[r["step_id"]].get("continue_on_failure") and not _has_ds(r)), None)
                            or next((r for r in base_sim_steps if r["status"] == "blocked"), None)
                            or next((r for r in base_sim_steps if r["status"] == "failed" and not _has_ds(r)), None)
                            or next((r for r in base_sim_steps if r["status"] in ("failed", "blocked")), None)
                        )
                    else:
                        trow = next((r for r in base_sim_steps if r["step_key"] == args.step_key), None)
                    if trow is not None and trow["status"] in ("failed", "blocked"):
                        rst = "pending" if trow["status"] == "blocked" and trow["matrix_index"] is None else "ready"
                        if by_def_overlay[trow["step_id"]]["type"] in ("gate", "checklist") and rst == "ready":
                            rst = "waiting_human"
                        trow["status"] = rst
                        trow["result_json"] = None
                        trow["reason"] = None

            if not definition or not base_sim_steps:
                return runtime_io
            if not any(r["status"] == "pending" and r["type"] in ("memory.recall", "memory.brief") for r in base_sim_steps):
                return runtime_io

            by_def = {s["id"]: s for s in definition["steps"]}
            mem_mode = run_meta.get("memory_mode")
            # Ordinary recall and brief cards can also be tagged false-positive.
            needs_fp_ancestry = mem_mode == "as_of_commit"
            if mem_mode in ("as_of_commit", "with_fp_only") and run_meta.get("commit_time"):
                as_of_dt = scenario_findings._parse_utc(run_meta.get("commit_time"))
            repo_root = scenario_steps._project_repo_root(conn, project_id, effective_root)
            sem_settings = api.semantic_settings(conn)

            for r in base_sim_steps:
                if r["status"] == "pending" and r["type"] == "memory.brief" and mem_mode != "clean":
                    bparams = (by_def.get(r["step_id"]) or {}).get("params") or {}
                    if mem_mode != "with_fp_only":
                        needs_brief_diff = True
                    if bparams.get("include_learnings") or mem_mode == "with_fp_only" or bool(run_meta.get("current_fp")):
                        needs_brief_git_spec = True
                        needs_fp_ancestry = True

            if needs_fp_ancestry and repo_root:
                fp_as_of_dt = None if run_meta.get("current_fp") else as_of_dt
                fp_revs = scenario_steps._collect_fp_created_revs(conn, project_id, as_of_dt=fp_as_of_dt)
    except (api.MemoryError, scenario_format.FormatError, LookupError, ValueError, TypeError, KeyError, sqlite3.Error):
        return runtime_io

    # Stage 1 (outside SQLite transactions): resolve Git diff spec & FP commit ancestry once up-front!
    git_spec = None
    if (needs_brief_diff or needs_brief_git_spec or needs_fp_ancestry) and repo_root:
        if project_id and (needs_brief_diff or needs_brief_git_spec):
            git_spec = scenario_findings.resolve_brief_git_spec(repo_root, redacted_inputs, run_meta)
        if needs_fp_ancestry:
            target_rev = str(run_meta.get("head_rev") or (git_spec or {}).get("target") or "HEAD")
            runtime_io["fp_ancestry"] = scenario_findings.check_git_ancestry(
                repo_root, fp_revs, target_rev=target_rev, require_commit_id=mem_mode in ("as_of_commit", "with_fp_only"),
            )
        if git_spec and needs_brief_diff and git_spec.get("base") and database is not None:
            where_imp = None
            if mem_mode == "as_of_commit" and as_of_dt is not None:
                where_imp = api.historical_card_filter(
                    scenario_steps._as_of_where_clause(as_of_dt), project_id, runtime_io.get("fp_ancestry"),
                )
            imp_args = SimpleNamespace(
                project=project_id,
                base=git_spec["base"],
                target=git_spec.get("target"),
                worktree=bool(git_spec.get("worktree")),
                repo=git_spec.get("repo"),
                limit=100,
                max_chars=100000,
                where=where_imp,
                max_edge_updated_at=as_of_dt if run_meta.get("memory_mode") == "as_of_commit" else None,
            )
            try:
                with api.transaction(conn, write=False):
                    git_spec["diff"] = api.git_impact_cards(conn, imp_args, database, states=["confirmed"])
            except (api.MemoryError, ValueError, OSError):
                git_spec["diff"] = None
        if needs_brief_diff or needs_brief_git_spec:
            runtime_io["brief_git_io"] = git_spec

    # Stage 2: exact iterative read-only DAG simulation with semantic embeddings computed outside SQLite tx!
    if sem_settings and mem_mode not in ("clean", "with_fp_only"):
        by_def = {s["id"]: s for s in definition["steps"]}
        embedded_queries = set()
        for _ in range(scenario_format.MAX_STEPS + 2):
            pending_embed = []
            sim_steps = [dict(r) for r in base_sim_steps]
            block_entries = dict(scenario_runs.decode_run_meta(sim_run_row).get("block_entries", {}))
            try:
                with api.transaction(conn, write=False):
                    for _ in range(scenario_format.MAX_STEPS + 5):
                        progressed = False
                        ctx = scenario_runs._context(
                            sim_run_row, sim_steps, definition,
                            project_path=effective_root, agent=active_agent,
                            now_dt=at_dt, secrets_runtime=sim_secrets, block_entries=block_entries,
                        )
                        for idx_r, row in enumerate(list(sim_steps)):
                            if row["status"] != "pending":
                                continue
                            spec = by_def[row["step_id"]]
                            if not all(scenario_runs._dependency_satisfied(dep, sim_steps, by_def) for dep in spec["needs"]):
                                continue
                            if progressed:
                                ctx = scenario_runs._context(
                                    sim_run_row, sim_steps, definition,
                                    project_path=effective_root, agent=active_agent,
                                    now_dt=at_dt, secrets_runtime=sim_secrets, block_entries=block_entries,
                                )
                            try:
                                enabled = scenario_compose.step_enabled(spec, by_def, sim_steps, ctx, block_entries)
                            except ValueError:
                                row["status"] = "blocked"
                                progressed = True
                                continue
                            if not enabled:
                                row["status"], row["reason"] = "skipped", "if evaluated to false"
                                progressed = True
                                continue
                            if "matrix" in spec and row["matrix_index"] is None:
                                try:
                                    combos = scenario_format.expand_matrix(spec, ctx)
                                except (templating.Unresolved, ValueError, api.MemoryError):
                                    row["status"] = "blocked"
                                    progressed = True
                                    continue
                                role, pinned = scenario_format.executor(spec)
                                init_st = "waiting_human" if role == "human" else "ready"
                                expanded = [
                                    {
                                        "step_key": "%s.%d" % (spec["id"], m_idx),
                                        "step_id": spec["id"], "position": row["position"],
                                        "matrix_index": m_idx,
                                        "matrix_json": scenario_format.canonical_json(combo),
                                        "type": spec["type"], "status": init_st,
                                        "executor_role": role, "executor_agent": pinned,
                                        "result_json": None, "reason": None,
                                        "lease_until": None, "claimed_by_chat": None, "finished_at": None,
                                    }
                                    for m_idx, combo in enumerate(combos)
                                ]
                                sim_steps[idx_r:idx_r + 1] = expanded
                                progressed = True
                                break
                            role, _ = scenario_format.executor(spec)
                            sparams = spec.get("params") or {}
                            if role == "richi":
                                stype = spec["type"]
                                try:
                                    if stype == "memory.recall":
                                        q = scenario_runs._render_field(
                                            sparams["query"], ctx, line=True, limit=2000, field="params.query", empty=False
                                        )
                                        if q not in embedded_queries:
                                            pending_embed.append(q)
                                            break
                                    elif stype == "memory.brief":
                                        q = scenario_runs._render_field(
                                            sparams["question"], ctx, line=False, limit=2000, field="params.question", empty=False
                                        )
                                        if q not in embedded_queries:
                                            pending_embed.append(q)
                                            break
                                    res_step = scenario_steps._run_richi_step(
                                        conn, api, database, sim_run_row, spec, ctx,
                                        step_rows=sim_steps, project_path=effective_root,
                                        runtime_io=runtime_io, simulate_only=True,
                                        definition=definition,
                                    )
                                    if res_step.get("status") == "skipped":
                                        row["status"] = "skipped"
                                        row["reason"] = str(res_step.get("reason") or "")
                                    else:
                                        row["status"] = "done"
                                        row["result_json"] = json.dumps(res_step, ensure_ascii=False, separators=(",", ":"))
                                    row["finished_at"] = at_iso
                                except (templating.Unresolved, ValueError, api.MemoryError):
                                    row["status"] = "blocked"
                                progressed = True
                            elif role == "human":
                                row["status"] = "waiting_human"
                                progressed = True
                            else:
                                row["status"] = "ready"
                                progressed = True
                        if pending_embed or not progressed:
                            break
            except (api.MemoryError, scenario_format.FormatError, ValueError, TypeError, KeyError, sqlite3.Error):
                break
            if not pending_embed:
                break
            runtime_io["query_vectors_cache"].update(api.embed_semantic_queries(sem_settings, pending_embed))
            embedded_queries.update(pending_embed)
    return runtime_io


def preflight(conn, args, api, *, request=None, project_path=None, database=None):
    """Run read-only settings/skill-catalog/filesystem/git/embedding work outside SQLite write locks (`B-02`)."""
    if args.command != "scenario":
        return None
    settings = agents.read_settings()
    author = rules.current_author(entries=settings.entries)
    out = {"settings": settings, "author": author}
    if args.action == "feedback":
        out["feedback_items"] = scenario_review.pin_feedback_revisions(conn, api, args.run_id, request, project_path)
        return out
    if args.action in ("next", "claim"):
        active_agent = getattr(args, "agent", None) or author.agent
        out["installed_skills"] = scenarios.installed_skills(active_agent, settings)
        will_claim = args.action == "claim" or bool(getattr(args, "claim", False))
        if will_claim and project_path is not None and scenario_registry.has_scenario_tables(conn):
            run_id = getattr(args, "run_id", None)
            needs_fp = False
            if run_id:
                with api.transaction(conn, write=False):
                    rrow = conn.execute("SELECT definition_json FROM scenario_runs WHERE id = ?", (run_id,)).fetchone()
                    if rrow and rrow[0]:
                        try:
                            defn = json.loads(rrow[0])
                        except (ValueError, TypeError):
                            defn = None
                        if isinstance(defn, dict) and isinstance(defn.get("steps"), list):
                            target_key = getattr(args, "step_key", None)
                            target_id = target_key.split(".", 1)[0] if isinstance(target_key, str) and target_key else None
                            for step in defn["steps"]:
                                if not isinstance(step, dict):
                                    continue
                                if target_id is not None and step.get("id") != target_id:
                                    continue
                                if any(isinstance(c, dict) and c.get("kind") == "no_dirty_git" for c in (step.get("checks") or ())):
                                    needs_fp = True
                                    break
                        if needs_fp:
                            _, effective_root = api.match_project_checkout(conn, project_path)
            if needs_fp:
                from . import scenario_findings
                out["claim_fingerprint"] = scenario_findings.compute_worktree_fingerprint(effective_root)
        out["runtime_io"] = _preflight_runtime_io(
            conn, args, api, request=request, project_path=project_path, database=database, author=author
        )
        return out
    if args.action == "release":
        if project_path is not None and scenario_registry.has_scenario_tables(conn):
            run_id = getattr(args, "run_id", None)
            needs_fp = False
            if run_id:
                with api.transaction(conn, write=False):
                    rrow = conn.execute("SELECT definition_json FROM scenario_runs WHERE id = ?", (run_id,)).fetchone()
                    if rrow and rrow[0]:
                        try:
                            defn = json.loads(rrow[0])
                        except (ValueError, TypeError):
                            defn = None
                        if isinstance(defn, dict) and isinstance(defn.get("steps"), list):
                            target_key = getattr(args, "step_key", None)
                            target_id = target_key.split(".", 1)[0] if isinstance(target_key, str) and target_key else None
                            for step in defn["steps"]:
                                if not isinstance(step, dict):
                                    continue
                                if target_id is not None and step.get("id") != target_id:
                                    continue
                                if any(
                                    isinstance(c, dict) and c.get("kind") == "no_dirty_git" and (c.get("mode") or "unchanged") != "clean"
                                    for c in (step.get("checks") or ())
                                ):
                                    needs_fp = True
                                    break
                        if needs_fp:
                            _, effective_root = api.match_project_checkout(conn, project_path)
            if needs_fp:
                from . import scenario_findings
                out["release_fingerprint"] = scenario_findings.compute_worktree_fingerprint(effective_root)
        return out
    if args.action == "report" and request is not None:
        at_dt = scenario_runs._now_dt(api)
        prepared = None
        if project_path is not None:
            with api.transaction(conn, write=False):
                checked_project, effective_root = api.match_project_checkout(conn, project_path)
                prepared = scenario_runs.prepare_report_preflight(
                    conn, api, args.run_id, args.step_key, request,
                    checked_project=checked_project, project_path=effective_root,
                    author=author, now_dt=at_dt,
                )
        else:
            with api.transaction(conn, write=False):
                prepared = scenario_runs.prepare_report_preflight(
                    conn, api, args.run_id, args.step_key, request,
                    checked_project=None, project_path=None,
                    author=author, now_dt=at_dt,
                )
        out["report_io"] = scenario_runs.run_report_preflight_io(prepared)
    rt_io = _preflight_runtime_io(
        conn, args, api, request=request, project_path=project_path, database=database, author=author
    )
    if rt_io is not None:
        out["runtime_io"] = rt_io
    return out


def _parse_secrets(raw_pairs, api, raw_env_pairs=None):
    if not raw_pairs and not raw_env_pairs:
        return None
    import os
    result = {}
    for pair in raw_pairs or ():
        if "=" not in pair:
            err = api.MemoryError("secret must have the form KEY=VALUE")
            err.code = "invalid_input"
            raise err
        key, val = pair.split("=", 1)
        result[key] = val
    for pair in raw_env_pairs or ():
        if "=" not in pair:
            err = api.MemoryError("secret-env must have the form KEY=ENV_VAR")
            err.code = "invalid_input"
            raise err
        key, env_name = pair.split("=", 1)
        if not env_name or env_name not in os.environ:
            err = api.MemoryError("environment variable %r is not set for secret %r" % (env_name, key))
            err.code = "invalid_input"
            raise err
        result[key] = os.environ[env_name]
    return result


def run(conn, args, api, database, *, workspace=None, checked_project=None, project_path=None,
        request=None, preflight_io=None):
    action = args.action
    pf = preflight_io if isinstance(preflight_io, dict) else {}
    settings = pf.get("settings") if "settings" in pf else agents.read_settings()
    author = pf.get("author") if "author" in pf else rules.current_author(entries=settings.entries)
    installed_kw = {"installed_skills": pf["installed_skills"]} if "installed_skills" in pf else {}
    report_io = pf.get("report_io")
    runtime_io = pf.get("runtime_io")

    if action == "templates":
        return scenarios.list_templates(category=args.category)
    if action == "list":
        return scenarios.listing(
            conn, api, workspace=workspace, global_scope=args.global_scope,
            project=args.project, category=args.category,
        )
    if action == "category":
        cact = args.category_action
        if cact == "list":
            return scenarios.categories_catalog(conn)
        if cact == "add":
            return scenarios.save_category(
                conn, api, args.category_id, title=args.title, description=args.description, mode="add",
            )
        if cact == "update":
            return scenarios.save_category(
                conn, api, args.category_id, title=args.title, description=args.description, mode="update",
            )
        return scenarios.remove_category(
            conn, api, args.category_id, clear_scenarios=bool(args.clear_scenarios), author=author,
        )
    if action == "show":
        # R2-J21: --project resolves project-first and falls back to global/builtin as documented.
        scope = "builtin" if args.builtin else ("global" if args.global_scope else None)
        project_id = args.project if args.project is not None else checked_project
        return scenarios.show(conn, api, args.id, project_id=project_id, scope=scope, agent=args.agent, settings=settings)
    if action == "copy":
        scope = "global" if args.global_scope else "project"
        return scenarios.copy_template(conn, api, args.template, new_id=args.new_id, scope=scope,
                                       project_id=args.project, checked_project=checked_project, author=author)
    if action == "apply":
        return scenarios.change(conn, request, api, checked_project=checked_project, author=author)
    if action == "plan":
        project_id = args.project if args.project is not None else checked_project
        secrets_runtime = _parse_secrets(None, api, getattr(args, "secret_envs", None))
        return scenarios.plan(conn, api, args.id, project_id=project_id, project_path=project_path,
                              scope=args.definition_scope, agent=args.agent, raw_inputs=args.inputs, inputs_json=request,
                              secrets_runtime=secrets_runtime, settings=settings)
    if action == "log":
        if args.older_than_hours is not None and not args.clear:
            raise scenarios._failure(api, "--older-than-hours requires --clear", "usage_error")
        if args.ttl_hours is not None:
            if args.scenario_id or args.run_id:
                raise scenarios._failure(api, "--ttl-hours applies to the whole workspace", "usage_error")
            return scenarios.set_journal_ttl(conn, api, args.ttl_hours)
        if args.clear:
            return scenarios.prune_log(conn, api, run_id=args.run_id, scenario_id=args.scenario_id,
                                       older_than_hours=args.older_than_hours)
        return scenarios.log(conn, scenario_id=args.scenario_id, run_id=args.run_id, entries=args.entries)
    if action == "hook":
        try:
            protocol = agents.hook_protocol_for(args.hook_format, entries=settings.entries)
        except ValueError as exc:
            err = api.MemoryError(str(exc))
            err.code = "invalid_input"
            raise err from exc
        project_id = args.project if args.project is not None else checked_project
        event = args.hook_event
        if event == "session-start":
            res = scenario_hooks.session_start(
                conn, api, chat=author.by, agent=args.agent or author.agent,
                project_id=project_id, entries=settings.entries,
            )
        elif event == "stop":
            res = scenario_hooks.stop_check(conn, api, chat=author.by, agent=args.agent or author.agent,
                                            project_id=project_id, project_path=project_path,
                                            entries=settings.entries,
                                            max_continuations=args.max_continuations)
        else:
            res = scenario_hooks.pre_compact(conn, api, chat=author.by, agent=args.agent or author.agent,
                                             project_id=project_id, project_path=project_path,
                                             entries=settings.entries)
        return scenario_hooks.format_agent_output(event, res, protocol, entries=settings.entries)
    if action == "run":
        project_id = args.project if args.project is not None else checked_project
        secrets_runtime = _parse_secrets(None, api, getattr(args, "secret_envs", None))
        return scenario_runs.start_run(conn, api, database, args.id, project_id=project_id,
                                       scope=args.definition_scope, project_path=project_path, raw_inputs=args.inputs,
                                       inputs_json=request, secrets_runtime=secrets_runtime,
                                       task_id=getattr(args, "task_id", None), author=author,
                                       runtime_io=runtime_io)
    if action == "link-task":
        return scenario_tasks.link_run_task(
            conn, api, args.run_id,
            task_id=args.task_id,
            new_task_title=args.new_task_title,
            new_task_outcome=args.new_task_outcome,
            clear=bool(args.clear),
            project_id=args.project,
            checked_project=checked_project,
            author=author,
        )
    if action == "baseline":
        return scenario_runs.set_baseline(conn, api, args.run_id, clear=args.clear,
                                          checked_project=checked_project, author=author)
    if action == "stats":
        project_id = args.project if args.project is not None else checked_project
        return scenario_runs.scenario_stats(
            conn, api, scenario_id=args.scenario, project_id=project_id,
            version=getattr(args, "version", None), last_n=getattr(args, "last_n", None),
            run_kind=getattr(args, "run_kind", "prod"),
        )
    if action == "catalog":
        return scenario_registry.platform_catalog(conn)
    if action == "review-hub":
        project_id = args.project if args.project is not None else checked_project
        return scenario_review.review_hub_snapshot(
            conn, api, project_id=project_id, limit=args.limit,
            strict_cli=True, checked_project=checked_project,
        )
    if action == "feedback":
        return scenario_review.record_feedback(
            conn, api, args.run_id, pf.get("feedback_items", request),
            checked_project=checked_project, author=author, allow_remember_pattern=True,
        )
    if action == "fork":
        return scenario_eval.fork_run(
            conn, api, database, args.run_id, args.from_step,
            use_latest=args.use_latest, dry_run=args.dry_run,
            checked_project=checked_project, project_path=project_path, author=author,
            runtime_io=runtime_io,
        )
    if action == "export":
        if args.force and args.out is None:
            err = api.MemoryError("--force requires --out FILE")
            err.code = "usage_error"
            raise err
        scope = "builtin" if args.builtin else ("global" if args.global_scope else None)
        return scenario_eval.export_scenario(
            conn, api, args.id, project_id=args.project, scope=scope, checked_project=checked_project,
        )
    if action == "import":
        scope = "global" if args.global_scope else "project"
        return scenario_eval.import_scenario(
            conn, api, request, scope=scope, project_id=args.project, checked_project=checked_project,
            trust_sha256=args.trust_sha256, replace=args.replace,
            inspect=bool(getattr(args, "inspect", False)), author=author,
        )
    if action == "golden":
        ga = args.golden_action
        if ga == "add":
            return scenario_eval.golden_add(
                conn, api, request, project_id=args.project, global_scope=args.global_scope,
                checked_project=checked_project, author=author,
            )
        if ga == "list":
            if args.global_scope:
                return scenario_eval.golden_list(conn, api=api, global_scope=True)
            project_id = args.project if args.project is not None else checked_project
            return scenario_eval.golden_list(conn, api=api, project_id=project_id)
        if ga == "remove":
            return scenario_eval.golden_remove(
                conn, api, args.case_id, project_id=args.project, global_scope=args.global_scope,
                checked_project=checked_project,
            )
    if action == "eval":
        _validate_eval_args(args, api)
        if args.score_run is not None:
            return scenario_eval.eval_score(
                conn, api, args.case_id, args.score_run.strip(),
                compare_run_id=args.compare_run.strip() if args.compare_run is not None else None,
                project_id=args.project,
                global_scope=bool(getattr(args, "global_scope", False)),
                checked_project=checked_project,
                expected_scenario_id=args.id,
            )
        secrets_runtime = _parse_secrets(None, api, getattr(args, "secret_envs", None))
        return scenario_eval.eval_start(
            conn, api, database, args.id, args.case_id,
            memory_mode=args.memory_mode,
            current_fp=bool(getattr(args, "current_fp", False)),
            project_id=args.project,
            global_scope=bool(getattr(args, "global_scope", False)),
            raw_inputs=args.inputs, inputs_json=request, secrets_runtime=secrets_runtime,
            checked_project=checked_project, project_path=project_path, author=author,
            runtime_io=runtime_io,
        )
    exp_rev = getattr(args, "expected_revision", None)
    if action == "next":
        secrets_runtime = _parse_secrets(args.secrets, api, getattr(args, "secret_envs", None))
        return scenario_runs.next_step(conn, api, database, args.run_id, claim=args.claim, step_key=args.step_key,
                                       checked_project=checked_project, project_path=project_path,
                                       agent=args.agent, author=author, secrets_runtime=secrets_runtime,
                                       expected_revision=exp_rev, claim_fingerprint=pf.get("claim_fingerprint"),
                                       runtime_io=runtime_io, **installed_kw)
    if action == "claim":
        secrets_runtime = _parse_secrets(args.secrets, api, getattr(args, "secret_envs", None))
        return scenario_runs.claim_step(conn, api, database, args.run_id, args.step_key,
                                        checked_project=checked_project, project_path=project_path,
                                        agent=args.agent, author=author, secrets_runtime=secrets_runtime,
                                        expected_revision=exp_rev, claim_fingerprint=pf.get("claim_fingerprint"),
                                        runtime_io=runtime_io, **installed_kw)
    if action == "release":
        return scenario_runs.release_step(conn, api, args.run_id, args.step_key,
                                          checked_project=checked_project, project_path=project_path,
                                          author=author, expected_revision=exp_rev,
                                          release_fingerprint=pf.get("release_fingerprint"))
    if action == "report":
        return scenario_runs.report_step(conn, api, database, args.run_id, args.step_key, request,
                                         checked_project=checked_project, project_path=project_path,
                                         author=author, expected_revision=exp_rev, preflight_io=report_io,
                                         runtime_io=runtime_io)
    if action == "answer":
        return scenario_runs.answer_step(conn, api, database, args.run_id, args.step_key, args.value,
                                         comment=args.comment, checked_project=checked_project,
                                         project_path=project_path, author=author, expected_revision=exp_rev,
                                         runtime_io=runtime_io)
    if action == "skip":
        return scenario_runs.skip_step(conn, api, database, args.run_id, args.step_key, args.reason,
                                       checked_project=checked_project, project_path=project_path,
                                       author=author, expected_revision=exp_rev, runtime_io=runtime_io)
    if action == "retry":
        return scenario_runs.retry_step(conn, api, database, args.run_id, args.step_key,
                                        checked_project=checked_project, project_path=project_path,
                                        author=author, expected_revision=exp_rev, runtime_io=runtime_io)
    if action in ("pause", "resume", "cancel"):
        return scenario_runs.set_run_state(conn, api, database, args.run_id, action,
                                           checked_project=checked_project, project_path=project_path,
                                           author=author, expected_revision=exp_rev, runtime_io=runtime_io)
    if action == "status":
        if getattr(args, "step_key", None) is not None:
            return scenario_runs.step_result(conn, api, args.run_id, args.step_key, checked_project=checked_project)
        return scenario_runs.run_status(conn, api, args.run_id, checked_project=checked_project,
                                        include_findings=bool(getattr(args, "findings", False)))
    if action == "runs":
        if args.mine:
            if not author.by:
                err = api.MemoryError("--mine requires a chat identity (--chat or RICHI_CHAT_ID)")
                err.code = "usage_error"
                raise err
            chat_filter = author.by
        else:
            chat_filter = args.filter_chat
        project_id = args.project if args.project is not None else checked_project
        return scenario_runs.list_runs(
            conn, api, active=args.active, chat=chat_filter,
            project_id=project_id, scenario_id=args.scenario,
            task_id=getattr(args, "task_id", None),
            unlinked=bool(getattr(args, "unlinked", False)),
            limit=args.limit,
        )
    raise api.MemoryError("Unknown scenario action: " + str(action))


def write_export_file(args, res, api, database):
    """Write exported scenario JSON atomically outside any SQLite transaction (no symlinks, no DB clobber)."""
    raw_out = getattr(args, "out", None)
    if not isinstance(raw_out, str) or not raw_out.strip() or "\x00" in raw_out:
        err = api.MemoryError("--out must be a valid file path")
        err.code = "invalid_input"
        raise err
    out_path = Path(raw_out).expanduser()
    if out_path.is_symlink():
        err = api.MemoryError("Refusing to write export to a symlink: " + str(out_path))
        err.code = "invalid_input"
        raise err
    resolved_out = out_path.resolve(strict=False)
    resolved_db = Path(database).expanduser().resolve(strict=False)
    db_files = {resolved_db.name, resolved_db.name + "-wal", resolved_db.name + "-shm", resolved_db.name + "-journal"}
    db_files_folded = {n.casefold() for n in db_files}
    db_candidates = [resolved_db.parent / n for n in db_files]
    is_db_target = False
    if resolved_out.parent == resolved_db.parent and resolved_out.name.casefold() in db_files_folded:
        is_db_target = True
    if not is_db_target and out_path.exists():
        for cand in db_candidates:
            try:
                if cand.exists() and os.path.samefile(str(out_path), str(cand)):
                    is_db_target = True
                    break
            except OSError:
                continue
    if not is_db_target and out_path.parent.exists() and resolved_db.parent.exists():
        try:
            if os.path.samefile(str(out_path.parent), str(resolved_db.parent)) and out_path.name.casefold() in db_files_folded:
                is_db_target = True
        except OSError:
            pass
    if is_db_target:
        err = api.MemoryError("Refusing to overwrite the store database file: " + str(out_path))
        err.code = "invalid_input"
        raise err
    if out_path.exists() and out_path.is_dir():
        err = api.MemoryError("Export --out path is a directory: " + str(out_path))
        err.code = "invalid_input"
        raise err
    force = bool(getattr(args, "force", False))
    if out_path.exists() and not force:
        err = api.MemoryError("Output file already exists (pass --force to overwrite): " + str(out_path))
        err.code = "exists"
        raise err
    text = json.dumps(res["definition"], ensure_ascii=False, indent=2) + "\n"
    tmp_name = None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(out_path.parent),
            prefix=".richi-export-", suffix=".tmp", delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if out_path.is_symlink():
            err = api.MemoryError("Refusing to write export to a symlink: " + str(out_path))
            err.code = "invalid_input"
            raise err
        if not force:
            try:
                os.link(tmp_name, str(out_path))
            except FileExistsError as exc:
                err = api.MemoryError("Output file already exists (pass --force to overwrite): " + str(out_path))
                err.code = "exists"
                raise err from exc
            os.unlink(tmp_name)
            tmp_name = None
        else:
            os.replace(tmp_name, str(out_path))
            tmp_name = None
    except OSError as exc:
        err = api.MemoryError("Cannot write export file: " + str(exc))
        err.code = "io_error"
        raise err from exc
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    res["written_to"] = str(out_path)
    return res

def map_snapshot(conn, api, workspace=None, *, run_limit=50, log_limit=100):
    """Complete read-only snapshot for the map's Scenarios tab (definitions, templates, runs, log, platform)."""
    schema_version = conn.execute("PRAGMA user_version").fetchone()[0]
    has_tables = scenario_registry.has_scenario_tables(conn)
    platform = scenario_registry.platform_catalog(conn)
    projects = [
        {"id": row[0], "name": row[1], "repo_path": row[2] or ""}
        for row in conn.execute("SELECT id, name, repo_path FROM projects ORDER BY name, id")
    ]
    stored, invalid, unsupported = scenarios.scan(conn)
    stored_ids = {item["id"] for item in stored}

    builtins = []
    for record in scenarios.builtin_templates().values():
        entry = dict(record)
        entry["builtin"] = True
        entry["shadowed"] = record["id"] in stored_ids
        builtins.append(entry)
    builtins.sort(key=lambda item: item["id"])

    runs = []
    runs_total = 0
    runs_waiting = 0
    waiting_queue = []
    stats = None
    if has_tables:
        runs_total = conn.execute("SELECT count(*) FROM scenario_runs").fetchone()[0]
        runs_waiting = conn.execute(
            "SELECT count(DISTINCT r.id) FROM scenario_runs r "
            "JOIN scenario_steps s ON s.run_id = r.id "
            "WHERE r.status IN ('running', 'waiting') AND s.status = 'waiting_human' "
            "AND r.run_kind <> 'eval'"
        ).fetchone()[0]
        runs = [
            dict(item, id=item["run_id"])
            for item in scenario_runs.list_runs(conn, api, limit=run_limit)["runs"]
        ]
        waiting_queue = scenario_runs.waiting_gates_queue(conn, limit=30)
        stats = scenario_runs.scenario_stats(conn, api, last_n=200)
        if runs:
            run_ids = [item["run_id"] for item in runs]
            placeholders = ",".join("?" for _ in run_ids)
            counts_by_run = {}
            for row in conn.execute(
                "SELECT run_id, status, count(*) FROM scenario_steps "
                "WHERE run_id IN (" + placeholders + ") GROUP BY run_id, status",
                run_ids,
            ):
                bucket = counts_by_run.setdefault(row[0], {"total": 0})
                bucket[row[1]] = row[2]
                bucket["total"] += row[2]
            for item in runs:
                counts = counts_by_run.get(item["run_id"], {"total": 0})
                item["step_counts"] = counts

    tasks = scenario_tasks.list_linkable_tasks(conn, limit=150)
    task_by_id = {t["id"]: t for t in tasks}
    for item in runs:
        utid = item.get("user_task_id")
        if not utid:
            continue
        tinfo = task_by_id.get(utid)
        if tinfo is None:
            tinfo = scenario_tasks._task_summary_dict(conn, utid)
            if tinfo is not None:
                task_by_id[utid] = tinfo
                if tinfo.get("knowledge_state") != "superseded":
                    tasks.append(tinfo)
        if tinfo is not None:
            item["user_task_title"] = tinfo["title"]
            item["user_task_stage"] = tinfo.get("board_stage") or tinfo.get("work_state") or tinfo.get("tracker_state")
            item["user_task_project"] = tinfo.get("project")

    journal = scenarios.log(conn, entries=log_limit)
    cat_prob = scenarios._categories_problem(conn)
    out_snap = {
        "view": "scenario-map",
        "workspace": workspace,
        "schema_version": schema_version,
        "platform": platform,
        "projects": projects,
        "tasks": tasks,
        "scenarios": stored,
        "builtin_templates": builtins,
        "custom_categories": scenarios.custom_categories(conn),
        "invalid_scenarios": invalid,
        "unsupported_scenarios": unsupported,
        "runs": runs,
        "runs_total": runs_total,
        "runs_waiting": runs_waiting,
        "waiting_queue": waiting_queue,
        "stats": stats,
        "runs_more": runs_total > len(runs),
        "log": journal["entries"],
        "log_more": journal["more"],
        "log_total": journal.get("total", len(journal["entries"])),
        "log_ttl_hours": journal.get("ttl_hours", scenarios.DEFAULT_JOURNAL_TTL_HOURS),
        "log_source": journal["source"],
        "limit_bytes": scenario_format.MAX_BYTES,
    }
    if cat_prob:
        out_snap["categories_problem"] = cat_prob
    return out_snap


def _map_worker_error(exc, api, *, expose=False):
    code = getattr(exc, "code", None)
    if api._store_busy(exc):
        payload = {"code": "busy"}
    elif code == "workspace_mismatch":
        payload = {"code": "workspace_mismatch"}
    elif expose and code and code not in {"unavailable", "io_error"}:
        payload = {"error": str(exc), "code": code}
    else:
        payload = {"code": "unavailable"}
    print(json.dumps(payload), file=sys.stderr)
    return 1


def map_list_worker(database, workspace, api):
    """Private map read of scenario definitions, templates, runs and unified journal."""
    try:
        with closing(api.connect_workspace(Path(database), readonly=True)) as conn, api.transaction(conn, write=False):
            api.backend(conn)
            payload = map_snapshot(conn, api, workspace=workspace)
    except (OSError, sqlite3.Error, api.MemoryError) as exc:
        return _map_worker_error(exc, api)
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return 0


def map_step_result_worker(database, run_id, step_key, api):
    """Load one step's structured output when the reader opens it."""
    try:
        with closing(api.connect_workspace(Path(database), readonly=True)) as conn, api.transaction(conn, write=False):
            api.backend(conn)
            result = scenario_runs.step_result(conn, api, run_id, step_key)
    except (OSError, sqlite3.Error, api.MemoryError) as exc:
        return _map_worker_error(exc, api, expose=True)
    payload = {key: result[key] for key in ("attempts", "status", "data")}
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return 0


def map_run_worker(database, run_id, api):
    """Private map read of one run's detailed step state and event journal."""
    try:
        with closing(api.connect_workspace(Path(database), readonly=True)) as conn, api.transaction(conn, write=False):
            api.backend(conn)
            run_data = scenario_runs.run_status(conn, api, run_id)
            run_row = conn.execute("SELECT * FROM scenario_runs WHERE id = ?", (run_id,)).fetchone()
            if run_row is not None and run_row["definition_json"]:
                from . import templating
                run_dict = dict(run_row)
                definition = json.loads(run_dict["definition_json"])
                step_rows = scenario_runs._load_steps(conn, run_id)
                repo_path = None
                if run_dict.get("project_id"):
                    prow = conn.execute(
                        "SELECT name, repo_path FROM projects WHERE id = ?", (run_dict["project_id"],)
                    ).fetchone()
                    if prow:
                        run_data["project_name"] = prow[0] or run_dict["project_id"]
                        if prow[1]:
                            repo_path = prow[1]
                            run_data["repo_path"] = repo_path
                base_ctx = scenario_runs._context(
                    run_dict, step_rows, definition,
                    project_path=repo_path, agent=run_dict.get("created_by_agent"),
                )

                def _try_render(template_text, ctx, *, line=False, limit=4000):
                    text = str(template_text or "")
                    if "{{" not in text:
                        return text[:limit]
                    try:
                        return scenario_runs._render_field(text, ctx, line=line, limit=limit, empty=False)
                    except (templating.TemplateError, templating.Unresolved, ValueError):
                        return text[:limit]

                run_data["scenario_title"] = definition.get("title") or run_data["scenario_id"]
                if run_data.get("user_task_id"):
                    utask = scenario_tasks._task_summary_dict(conn, run_data["user_task_id"])
                    if utask is not None:
                        run_data["user_task"] = utask
                    run_data["sibling_runs"] = scenario_tasks.sibling_runs_light(
                        conn, run_data["user_task_id"], current_run_id=run_id, limit=50
                    )
                def_steps = [step for step in definition.get("steps", []) if isinstance(step, dict)]
                run_data["definition_steps"] = [
                    {
                        "id": step.get("id", ""),
                        "title": step.get("title") or step.get("id", ""),
                        "type": step.get("type", "instruction"),
                        "needs": list(step.get("needs") or []),
                        "subagent": bool((step.get("hints") or {}).get("subagent")),
                        **({"block_parent": step["_block_parent"]} if step.get("_block_parent") else {}),
                        **({"block_source": step["_block_source"]} if step.get("_block_source") else {}),
                    }
                    for step in def_steps
                ]
                if isinstance(definition.get("layout"), dict):
                    run_data["layout"] = definition["layout"]
                by_id = {step["id"]: step for step in def_steps if "id" in step}
                record_verifiers = {spec.get("params", {}).get("verified_by") for spec in def_steps
                                    if spec.get("type") == "memory.record"}
                results_by_key = {row["step_key"]: row["result_json"] for row in step_rows}
                for step in run_data.get("steps", []):
                    result_json = results_by_key.get(step["key"])
                    result = json.loads(result_json).get("data") if result_json else None
                    step.update(scenario_findings.map_step_evidence(run_data["scenario_id"], step, result))
                    if step["id"] in record_verifiers:
                        step["verifies_record"] = True
                    spec = by_id.get(step.get("id"))
                    if not spec:
                        continue
                    step_ctx = dict(base_ctx)
                    if isinstance(step.get("matrix"), dict):
                        step_ctx["matrix"] = step["matrix"]
                    step["title"] = _try_render(spec.get("title") or step["id"], step_ctx, line=True, limit=200)
                    params = spec.get("params") or {}
                    if spec.get("type") == "gate":
                        step["gate"] = {
                            "question": _try_render(params.get("question", ""), step_ctx, line=False, limit=4000),
                            "options": list(params.get("options") or []),
                            "allow_comment": params.get("allow_comment") is not False,
                        }
                    elif spec.get("type") == "checklist":
                        rendered_items = []
                        for item in params.get("items") or []:
                            if isinstance(item, dict):
                                rendered_items.append({
                                    **item,
                                    "text": _try_render(item.get("text", ""), step_ctx, line=True, limit=1000),
                                })
                            else:
                                rendered_items.append(_try_render(item, step_ctx, line=True, limit=1000))
                        step["checklist"] = {"items": rendered_items}
                deduped, dmeta = scenario_review._extract_run_findings(definition, step_rows)
                rem_map = scenario_findings.remediated_files_by_step(definition, step_rows, manual_skips=scenario_runs.decode_run_meta(run_dict).get("manual_skips") or ())
                fb_map = scenario_review.parse_feedback_json(run_dict.get("feedback_json"))
                run_findings = []
                for f in deduped[:200]:
                    raw_fb = fb_map.get(f["finding_id"])
                    fb = raw_fb if isinstance(raw_fb, dict) else {}
                    f_item = dict(f)
                    f_item.update({
                        "run_id": run_id,
                        "scenario_id": run_data["scenario_id"],
                        "scenario_title": run_data["scenario_title"],
                        "project_id": run_data.get("project_id"),
                        "verdict": fb.get("verdict"),
                        "resolution": fb.get("resolution") or scenario_findings.default_finding_resolution(f, rem_map),
                        "note": fb.get("note") or "",
                        "pattern_entry_id": fb.get("pattern_entry_id"),
                    })
                    run_findings.append(f_item)
                run_data["findings"] = run_findings
                run_data["findings_meta"] = dmeta
            events = scenarios.log(conn, run_id=run_id, entries=100)
            payload = {
                "run": run_data,
                "log": events["entries"],
                "log_more": events["more"],
                "log_total": events.get("total", len(events["entries"])),
            }
    except api.NotFoundError as exc:
        print(json.dumps({"error": str(exc), "code": "not_found"}), file=sys.stderr)
        return 1
    except api.MemoryError as exc:
        return _map_worker_error(exc, api, expose=True)
    except (OSError, sqlite3.Error) as exc:
        return _map_worker_error(exc, api)
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return 0


def map_review_worker(database, project_id, api):
    """Private map read of Review Hub KPIs, deduped findings inbox, and FP patterns."""
    try:
        with closing(api.connect_workspace(Path(database), readonly=True, timeout=5)) as conn:
            with api.transaction(conn, write=False):
                api.backend(conn)
                payload = scenario_review.review_hub_snapshot(conn, api, project_id=project_id or None)
    except api.NotFoundError as exc:
        print(json.dumps({"error": str(exc), "code": "not_found"}), file=sys.stderr)
        return 1
    except api.MemoryError as exc:
        return _map_worker_error(exc, api, expose=True)
    except (OSError, sqlite3.Error) as exc:
        return _map_worker_error(exc, api)
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return 0


def map_feedback_worker(database, api):
    """Scoped map write of finding feedback into `scenario_runs.feedback_json` (never `entries`)."""
    raw = sys.stdin.buffer.read(scenario_review.MAX_FEEDBACK_BYTES + 1)
    if len(raw) > scenario_review.MAX_FEEDBACK_BYTES:
        print(json.dumps({"error": "Feedback body is too large", "code": "limit"}), file=sys.stderr)
        return 1
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        print(json.dumps({"error": "Invalid feedback JSON", "code": "invalid_request"}), file=sys.stderr)
        return 1
    if not isinstance(body, dict) or not isinstance(body.get("run_id"), str) or not isinstance(body.get("items"), list):
        print(json.dumps({"error": "Feedback requires run_id and items list", "code": "invalid_request"}), file=sys.stderr)
        return 1
    try:
        with closing(api.connect_workspace(Path(database), readonly=False, timeout=5)) as conn:
            with api.transaction(conn, write=True):
                api.backend(conn)
                payload = scenario_review.record_feedback(
                    conn, api, body["run_id"], body["items"],
                    author=rules.current_author(), allow_remember_pattern=False,
                )
    except api.NotFoundError as exc:
        print(json.dumps({"error": str(exc), "code": "not_found"}), file=sys.stderr)
        return 1
    except api.MemoryError as exc:
        return _map_worker_error(exc, api, expose=True)
    except (OSError, sqlite3.Error) as exc:
        return _map_worker_error(exc, api)
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return 0


def map_link_task_worker(database, api):
    """Scoped map write for linking backlog tasks or managing scenario journal retention/cleanup."""
    raw = sys.stdin.buffer.read(scenario_http.MAX_LINK_TASK_BYTES + 1)
    if len(raw) > scenario_http.MAX_LINK_TASK_BYTES:
        print(json.dumps({"error": "Request body is too large", "code": "limit"}), file=sys.stderr)
        return 1
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        print(json.dumps({"error": "Invalid request JSON", "code": "invalid_request"}), file=sys.stderr)
        return 1
    if not isinstance(body, dict):
        print(json.dumps({"error": "Invalid request object", "code": "invalid_request"}), file=sys.stderr)
        return 1
    act = body.get("action")
    if act == "link_task":
        allowed = {"action", "run_id", "task_id", "new_task_title", "new_task_outcome", "clear", "project", "request_id"}
        if (
            not isinstance(body.get("run_id"), str)
            or set(body) - allowed
            or not isinstance(body.get("clear", False), bool)
            or any(
                body.get(k) is not None and not isinstance(body.get(k), str)
                for k in ("task_id", "new_task_title", "new_task_outcome", "project", "request_id")
            )
        ):
            print(json.dumps({"error": "Invalid link_task request fields", "code": "invalid_request"}), file=sys.stderr)
            return 1
    elif act == "clear_log":
        allowed = {"action", "older_than_hours", "run_id", "scenario_id"}
        oth = body.get("older_than_hours")
        if (
            set(body) - allowed
            or (oth is not None and (not isinstance(oth, int) or isinstance(oth, bool)))
            or any(body.get(k) is not None and not isinstance(body.get(k), str) for k in ("run_id", "scenario_id"))
        ):
            print(json.dumps({"error": "Invalid clear_log request fields", "code": "invalid_request"}), file=sys.stderr)
            return 1
    elif act == "set_log_ttl":
        ttl_val = body.get("ttl_hours")
        if set(body) - {"action", "ttl_hours"} or not isinstance(ttl_val, int) or isinstance(ttl_val, bool):
            print(json.dumps({"error": "Invalid set_log_ttl request fields", "code": "invalid_request"}), file=sys.stderr)
            return 1
    elif act == "save_category":
        allowed = {"action", "id", "title", "description", "mode"}
        if (
            set(body) - allowed
            or not isinstance(body.get("id"), str)
            or (body.get("title") is not None and not isinstance(body.get("title"), str))
            or (body.get("description") is not None and not isinstance(body.get("description"), str))
            or body.get("mode", "upsert") not in ("add", "update", "upsert")
        ):
            print(json.dumps({"error": "Invalid save_category request fields", "code": "invalid_request"}), file=sys.stderr)
            return 1
    elif act == "remove_category":
        if (set(body) - {"action", "id", "clear_scenarios"} or not isinstance(body.get("id"), str)
                or not isinstance(body.get("clear_scenarios", False), bool)):
            print(json.dumps({"error": "Invalid remove_category request fields", "code": "invalid_request"}), file=sys.stderr)
            return 1
    else:
        print(json.dumps({"error": "Unknown auxiliary scenario action", "code": "invalid_request"}), file=sys.stderr)
        return 1
    try:
        with closing(api.connect_workspace(Path(database), readonly=False, timeout=5)) as conn:
            with api.transaction(conn, write=True):
                api.backend(conn)
                if act == "link_task":
                    payload = scenario_tasks.link_run_task(
                        conn,
                        api,
                        body["run_id"],
                        task_id=body.get("task_id"),
                        new_task_title=body.get("new_task_title"),
                        new_task_outcome=body.get("new_task_outcome"),
                        clear=bool(body.get("clear", False)),
                        project_id=body.get("project"),
                        request_id=body.get("request_id"),
                        author=rules.current_author(),
                    )
                elif act == "clear_log":
                    payload = scenarios.prune_log(
                        conn,
                        api,
                        older_than_hours=body.get("older_than_hours"),
                        run_id=body.get("run_id"),
                        scenario_id=body.get("scenario_id"),
                    )
                elif act == "save_category":
                    payload = scenarios.save_category(
                        conn,
                        api,
                        body["id"],
                        title=body.get("title"),
                        description=body.get("description"),
                        mode=body.get("mode", "upsert"),
                    )
                elif act == "remove_category":
                    payload = scenarios.remove_category(
                        conn, api, body["id"], clear_scenarios=bool(body.get("clear_scenarios", False)),
                        author=rules.current_author(),
                    )
                else:
                    payload = scenarios.set_journal_ttl(conn, api, body["ttl_hours"])
    except api.NotFoundError as exc:
        print(json.dumps({"error": str(exc), "code": "not_found"}), file=sys.stderr)
        return 1
    except api.MemoryError as exc:
        return _map_worker_error(exc, api, expose=True)
    except (OSError, sqlite3.Error) as exc:
        return _map_worker_error(exc, api)
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return 0
