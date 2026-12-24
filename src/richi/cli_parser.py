"""CLI declarations, separate from storage and command execution.

The launcher owns recovery-command parsing independently of the selected runtime.
Command builders receive only argument types, never the storage module.
Every command and option carries a help string; cli_help adds the longer
pages, examples and the grouped overview when help is printed.
"""
import argparse
import os
from pathlib import Path
from types import SimpleNamespace

from . import compact, graph

# Set by a running map that checks this runtime before handing itself off to
# it (richi_launcher.maps.PROBE_ENV). --version then also names what this
# runtime's map server takes over, and fails if that server cannot be imported.
MAP_PROBE_ENV = "RICHI_MAP_PROBE"


class _Version(argparse._VersionAction):
    """--version; a version action still, so help pages and the documentation
    validator treat it as one."""

    def __call__(self, parser, namespace, values, option_string=None):
        if os.environ.get(MAP_PROBE_ENV) == "1":
            from .serve import answer_probe
            answer_probe()
        print(self.version, flush=True)
        parser.exit()


BOOST = "Boost this project's records in ranking (not a filter; see --where)"
QUESTION = "Question or keywords; try both RU and EN terms"
TAGLINE = "local engineering memory for projects and AI agents"
# Commands the installed launcher parses and runs itself, with the summaries
# that `richi help` lists. The runtime declares them only so the list is
# complete and a direct runtime call is refused; their pages and options live
# in the launcher (scripts/check_cli_docs.py keeps both sides equal).
LAUNCHER_COMMANDS = {
    "agents": "Find local AI agents and connect one",
    "setup": "Connect this installation to an AI agent",
    "update": "Check, install or roll back stable Richi releases",
    "status": "Diagnose the chat binding, workspace, runtime and project paths",
    "workspace": "List, create, inspect or select isolated workspaces",
    "use": "Select the default workspace for future terminal commands",
    "chat": "Show or set the workspace bound to an agent chat",
    "config": "Inspect effective settings and choose installed or development code",
}


def gb_to_bytes(value):
    """Keep the CLI's decimal units exact; a positive threshold is at least one byte."""
    from decimal import Decimal, InvalidOperation

    try:
        gb = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("Use a nonnegative decimal number of GB") from None
    if not gb.is_finite() or gb < 0 or gb > Decimal("9223372036.854775807"):
        raise argparse.ArgumentTypeError("Use a finite nonnegative GB threshold within signed 64-bit byte range")
    if gb == 0:
        return 0
    if gb < Decimal("0.000000001"):
        return 1
    numerator, denominator = gb.as_integer_ratio()
    return (numerator * 1_000_000_000 + denominator - 1) // denominator


def add_freshness_commands(commands, limit, positive_int, bounded):
    fresh = commands.add_parser("freshness", help="Inspect conditional TTL, check local Git drift and run one-click freshness actions")
    actions = fresh.add_subparsers(dest="action", required=True)

    status = actions.add_parser("status", help="Show workspace or project freshness counts and actionable records")
    status.add_argument("--project", help="Inspect strict membership/scope of one registered project")
    status.add_argument("--check-git", action="store_true",
                        help="Compare Git anchors with local HEAD without checkout and refresh the cache")
    status.add_argument("--group", choices=("git_drift", "ttl_expired", "hypothesis_quarantine", "unverified"),
                        metavar="GROUP",
                        help="Filter items to one bucket: git_drift, ttl_expired, hypothesis_quarantine, unverified")
    status.add_argument("--limit", type=limit, default=20)
    status.add_argument("--offset", type=int, default=0,
                        help="Start at this zero-based position; use next_offset to continue (default: 0)")
    status.add_argument("--max-chars", type=compact.max_chars, default=16000)
    status.add_argument("--as-of", metavar="DATE", help="ISO date for reproducible age checks (default: today in UTC)")

    show = actions.add_parser("show", help="Show full freshness calculation, inheritance source and Git checks for one record")
    show.add_argument("ref", metavar="REF", help="Exact entry:<id>, entity:<id>, or edge:<id> reference")
    show.add_argument("--check-git", action="store_true", help="Compare attached Git anchors with local HEAD now")
    show.add_argument("--as-of", metavar="DATE", help="ISO date for reproducible age checks (default: today in UTC)")

    confirm = actions.add_parser("confirm", help="Update verified_at to today and optionally re-anchor clean committed Git bytes")
    confirm.add_argument("ref", metavar="REF", help="Exact entry:<id>, entity:<id>, or edge:<id> reference")
    confirm.add_argument("--expected-updated-at", required=True, metavar="TIMESTAMP",
                         help="Current updated_at from a fresh read; concurrent changes are rejected")
    confirm.add_argument("--verified-at", metavar="DATE", help="ISO date or timestamp to store (default: today in UTC)")
    confirm.add_argument("--reanchor-git", action="store_true",
                         help="Capture clean committed bytes for source.git anchors; requires --reason")
    confirm.add_argument("--source", type=positive_int, metavar="N",
                         help="1-based source index to re-anchor (default: all structured Git anchors)")
    confirm.add_argument("--repo", metavar="PATH", help="Optional linked worktree of the registered repository")
    confirm.add_argument("--rev", default="HEAD", help="Clean local commit ref to re-anchor to (default: HEAD)")
    confirm.add_argument("--reason", metavar="TEXT",
                         help="Short rationale recorded in the audit log; required with --reanchor-git")

    setter = actions.add_parser("set", help="Pin, snooze, override or clear per-record freshness settings")
    setter.add_argument("ref", metavar="REF", help="Exact entry:<id>, entity:<id>, or edge:<id> reference")
    setter.add_argument("--pin", action="store_true",
                        help="Disable calendar TTL permanently while keeping Git drift active")
    setter.add_argument("--unpin", action="store_true",
                        help="Clear pinned mode while keeping any custom snooze or trigger")
    setter.add_argument("--mode", choices=("pinned", "git_only", "calendar", "git_and_calendar", "inherit"),
                        metavar="MODE",
                        help="Freshness mode override: pinned, git_only, calendar, git_and_calendar, inherit")
    setter.add_argument("--ttl-days", type=bounded(1, 36500, "ttl-days"), metavar="N",
                        help="Custom calendar TTL in days (1-36500)")
    setter.add_argument("--git-trigger", choices=("bytes", "contract_hash"), metavar="TRIGGER",
                        help="Git drift trigger: bytes or contract_hash (falls back to bytes until richi arch)")
    setter.add_argument("--snooze-days", type=bounded(1, 3650, "snooze-days"), metavar="N",
                        help="Suppress calendar aging for N days from today (1-3650)")
    setter.add_argument("--snooze-until", metavar="DATE",
                        help="Suppress calendar aging strictly before this UTC ISO date")
    setter.add_argument("--clear-snooze", action="store_true",
                        help="Clear snooze_until while keeping pinned or custom TTL mode")
    setter.add_argument("--clear", action="store_true", help="Remove this record's freshness override")
    setter.add_argument("--reason", metavar="TEXT", help="Short rationale stored with the override")
    setter.add_argument("--also-confirm", action="store_true",
                        help="Also set verified_at to today when empty; requires --expected-updated-at")
    setter.add_argument("--expected-updated-at", metavar="TIMESTAMP",
                        help="Current updated_at required with --also-confirm")

    archive = actions.add_parser("archive", help="Move a non-tracker draft hypothesis to superseded while keeping history")
    archive.add_argument("ref", metavar="REF", help="Exact entry:<id> or entity:<id> reference in hypothesis state")
    archive.add_argument("--expected-updated-at", required=True, metavar="TIMESTAMP",
                         help="Current updated_at from a fresh read; concurrent changes are rejected")
    archive.add_argument("--reason", metavar="TEXT", help="Short rationale recorded in the audit log")

    policy = actions.add_parser("policy", help="Inspect or manage workspace/project freshness defaults and group rules")
    pol_actions = policy.add_subparsers(dest="policy_action", required=True)

    pol_show = pol_actions.add_parser("show", help="Show effective defaults, rules, overrides and unreadable policy rows")
    pol_show.add_argument("--project", help="Show effective settings and rules for this registered project")

    pol_set = pol_actions.add_parser("set", help="Change auto-class TTL defaults or notification thresholds")
    pol_target = pol_set.add_mutually_exclusive_group(required=True)
    pol_target.add_argument("--workspace", dest="policy_workspace", action="store_true",
                            help="Update workspace-wide defaults")
    pol_target.add_argument("--project", help="Update defaults for this registered project")
    pol_set.add_argument("--code-git-mode", choices=("pinned", "git_only", "calendar", "git_and_calendar"),
                         metavar="MODE",
                         help="Default mode for Git-anchored code records: pinned, git_only, calendar, git_and_calendar")
    pol_code_days = pol_set.add_mutually_exclusive_group()
    pol_code_days.add_argument("--code-git-days", type=bounded(1, 36500, "code-git-days"), metavar="N",
                               help="Default calendar TTL in days when code-git-mode uses calendar, 1-36500 (default: 180)")
    pol_code_days.add_argument("--clear-code-git-days", action="store_true",
                               help="Clear an explicit code-git calendar TTL so it inherits or uses living-days")
    pol_set.add_argument("--external-days", type=bounded(1, 36500, "external-days"), metavar="N",
                         help="Default calendar TTL in days for external sources, 1-36500 (default: 90)")
    pol_set.add_argument("--hypothesis-days", type=bounded(1, 36500, "hypothesis-days"), metavar="N",
                         help="Default quarantine TTL in days for non-tracker hypotheses, 1-36500 (default: 14)")
    pol_set.add_argument("--living-days", type=bounded(1, 36500, "living-days"), metavar="N",
                         help="Default calendar TTL in days for other living confirmed records, 1-36500 (default: 180)")
    pol_set.add_argument("--mixed-mode", choices=("git_only", "git_and_calendar"), metavar="MODE",
                         help="Policy for records with both Git anchors and external URLs: git_only or git_and_calendar")
    pol_set.add_argument("--notify-threshold", type=bounded(0, 10000, "notify-threshold"), metavar="N",
                         help="Aging record count to trigger a map notification, 0-10000 (0 disables; default: 5)")
    pol_set.add_argument("--notify-on-decision-git-drift", dest="notify_drift",
                         choices=("on", "off"), metavar="on|off",
                         help="Notify in the map on decision or procedure Git drift: on or off (default: on)")

    pol_reset = pol_actions.add_parser("reset", help="Reset workspace or project freshness defaults to inherited values")
    pol_reset_target = pol_reset.add_mutually_exclusive_group(required=True)
    pol_reset_target.add_argument("--workspace", dest="policy_workspace", action="store_true",
                                  help="Reset workspace-wide defaults back to built-in values")
    pol_reset_target.add_argument("--project", help="Remove project overrides so this project inherits from workspace")

    rule_add = pol_actions.add_parser("rule-add", help="Create or update a group freshness rule by path, kind or arch selector")
    rule_add.add_argument("id", metavar="ID", help="Stable rule ID (1-100 letters, digits, '.', '_', ':' or '-')")
    rule_scope = rule_add.add_mutually_exclusive_group(required=True)
    rule_scope.add_argument("--workspace", dest="policy_workspace", action="store_true",
                            help="Apply rule to all projects in this workspace")
    rule_scope.add_argument("--project", help="Apply rule only to this registered project")
    rule_add.add_argument("--mode", required=True, choices=("pinned", "git_only", "calendar", "git_and_calendar"),
                          metavar="MODE",
                          help="Freshness mode enforced by this rule: pinned, git_only, calendar, git_and_calendar")
    rule_add.add_argument("--ttl-days", type=bounded(1, 36500, "ttl-days"), metavar="N",
                          help="Calendar TTL in days for calendar modes (1-36500)")
    rule_add.add_argument("--path", dest="paths", action="append",
                          help="Repository-relative POSIX glob matched against Git anchor paths; repeatable")
    rule_add.add_argument("--kind", dest="kinds", action="append", metavar="KIND",
                          help="Entry or entity kind to match; repeatable")
    rule_add.add_argument("--source-type", dest="source_types", action="append", metavar="TYPE",
                          help="Source type to match; repeatable")
    rule_add.add_argument("--arch-node", dest="arch_nodes", action="append", metavar="ID",
                          help="Reserved richi arch node ID selector; repeatable")
    rule_add.add_argument("--arch-zone", dest="arch_zones", action="append", metavar="ZONE",
                          help="Reserved richi arch zone selector; repeatable")
    rule_add.add_argument("--git-trigger", choices=("bytes", "contract_hash"), metavar="TRIGGER",
                          help="Git drift trigger: bytes or contract_hash (default: bytes)")
    rule_add.add_argument("--priority", type=bounded(-1000, 1000, "priority"), default=0, metavar="N",
                          help="Rule precedence within the same scope, -1000-1000 (default: 0)")
    rule_add.add_argument("--reason", metavar="TEXT", help="Short explanation for this rule")

    rule_rm = pol_actions.add_parser("rule-remove", help="Delete a stored group freshness rule using its updated_at")
    rule_rm.add_argument("id", metavar="ID", help="ID of the freshness rule to remove")
    rule_rm.add_argument("--expected-updated-at", required=True, metavar="TIMESTAMP",
                         help="Rule updated_at from freshness policy show; conflicts are rejected")

    handoff = actions.add_parser("handoff", help="Build a deterministic review prompt and JSON packet for a service chat")
    handoff.add_argument("--project", help="Restrict packet to this registered project")
    handoff.add_argument("--ref", dest="refs", action="append",
                         help="Exact record ref to include; repeatable (default: actionable queue)")
    handoff.add_argument("--format", dest="output_format", choices=("prompt", "json"), metavar="FMT", default="prompt",
                         help="Output emphasis: prompt or json (default: prompt)")
    handoff.add_argument("--as-of", metavar="DATE", help="ISO date for reproducible evaluation (default: today in UTC)")


def add_sanitizer_commands(commands):
    from .sanitizer_schedule import MAX_INTERVAL_HOURS

    sanitizer = commands.add_parser("sanitizer", help="Monitor free disk space and registered experiment leftovers")
    actions = sanitizer.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="Show the selected workspace's sanitizer configuration and last check")
    check = actions.add_parser("check", help="Check free space and registered experiment files now")
    mode = check.add_mutually_exclusive_group()
    mode.add_argument("--notify", action="store_true", help="Request a local notification when a threshold is reached")
    mode.add_argument("--discover", action="store_true",
                      help="Scan local paths on this computer and save cleanup recommendations for review")
    configure = actions.add_parser("configure", help="Change the background schedule or disk thresholds for this workspace")
    mode = configure.add_mutually_exclusive_group()
    mode.add_argument("--enable", dest="enabled", action="store_const", const=True,
                      help="Enable background checks through the local scheduler")
    mode.add_argument("--disable", dest="enabled", action="store_const", const=False,
                      help="Disable background checks and keep the interval")
    configure.add_argument("--interval-hours", type=compact.bounded(1, MAX_INTERVAL_HOURS, "interval-hours"), metavar="N",
                           help="Set the time between background checks in whole hours, {range} (default 1)")
    configure.add_argument("--min-free-gb", dest="min_free_bytes", type=gb_to_bytes, metavar="N",
                           help="Minimum free space in decimal GB (default 20, zero disables this threshold)")
    configure.add_argument("--growth-gb", dest="growth_bytes", type=gb_to_bytes, metavar="N",
                           help="Alert when a directory grows by N decimal GB within the check interval plus one hour (0 disables)")
    configure.add_argument("--leftover-gb", dest="leftover_bytes", type=gb_to_bytes, metavar="N",
                           help="Experiment leftover threshold in decimal GB (default 5, zero disables this threshold)")


def add_cleanup_commands(commands):
    cleanup = commands.add_parser("cleanup", help="Track an experiment's scratch files and review them for removal")
    actions = cleanup.add_subparsers(dest="action", required=True)
    actions.add_parser("start", help="Create an experiment and its scratch directory")
    track = actions.add_parser("track", help="Register one temporary path or linked Git worktree")
    report = actions.add_parser("report", help="Inspect experiment paths and print a cleanup proposal")
    apply = actions.add_parser("apply", help="Remove exact paths approved from a current proposal")
    for action in (track, report, apply):
        action.add_argument("experiment", metavar="EXPERIMENT", help="Experiment ID returned by cleanup start")
    track.add_argument("path", metavar="PATH", help="Path to register in this experiment")
    track.add_argument("--kind", required=True, choices=("temp", "worktree"),
                       help="Record temporary data or a linked Git worktree")
    apply.add_argument("--proposal", required=True, metavar="TOKEN", help="Proposal token from cleanup report")
    apply.add_argument("--path", dest="paths", action="append", required=True, metavar="PATH",
                       help="Exact path approved for removal from this report (repeat for each selection)")


def add_checkpoint_commands(commands, bounded):
    actions = commands.add_parser("checkpoint", help="Record task decisions and check earlier attempts").add_subparsers(
        dest="action", required=True)
    from .checkpoint_data.hooks import EVENTS
    hook = actions.add_parser("hook", help="Process an ordinary chat event for a checked project")
    hook.add_argument("--agent", help="Built-in or configured agent ID (defaults to the current agent)")
    hook.add_argument("--mode", choices=("remind", "once"), default="remind",
                      help="Remind only, or allow one final review after a result (default: %(default)s)")
    event = hook.add_mutually_exclusive_group()
    event.add_argument("--event", choices=EVENTS, metavar="EVENT",
                       help="Event instead of JSON on stdin. Choose from %(choices)s.")
    event.add_argument("--skip", metavar="REASON", help="Acknowledge this outcome without recording a checkpoint")
    event.add_argument("--covered", metavar="ID", help="Acknowledge an existing current checkpoint for the assignment")
    listing = actions.add_parser("list", help="Read the current checkpoint for each topic, newest first")
    check = actions.add_parser("check", help="Compare proposed conditions with the latest checkpoint for a topic")
    put = actions.add_parser("put", help="Append a task checkpoint with its reason and evidence")
    confirm = actions.add_parser("confirm", help="Re-confirm a current checkpoint against updated entries or dependencies")
    resume = actions.add_parser("resume", help="Inspect interrupted topics, surviving scratch files and continuation steps")
    diff = actions.add_parser("diff", help="Compare two checkpoint versions, conditions, measurements and sources")
    impact = actions.add_parser("impact", help="Trace dependent conclusions and project records affected by a checkpoint")
    report = actions.add_parser("report", help="Assemble a sourced task decision and measurement report")
    for action in (listing, check, put, confirm, resume, diff, impact, report):
        action.add_argument("task", metavar="TASK", help="Exact task entry ID, for example task:EXAMPLE-17")
        action.add_argument("--project", help="Registered project ID (required unless --project-path selects it)")
    listing.add_argument("--history", action="store_true", help="Include earlier checkpoints for each topic")
    listing.add_argument("--topic", help="Return only this exact topic")
    listing.add_argument("--limit", type=bounded(1, 100, "limit"), default=20)
    listing.add_argument("--offset", type=bounded(0, 2**63 - 1, "offset"), default=0,
                         help="Zero-based position from next_offset, {range} (default: %(default)s)")
    check.add_argument("--topic", required=True, help="Stable topic key from checkpoint list")
    check.add_argument("--condition", metavar="KEY=VALUE", action="append", default=[],
                       help="Proposed condition, repeated once per key for the complete comparison")
    put.add_argument("--json", required=True, metavar="FILE")
    confirm.add_argument("checkpoint", metavar="CHECKPOINT", help="Exact current checkpoint ID to confirm")
    confirm.add_argument("--id", required=True, metavar="NEW_ID", help="New checkpoint ID for the confirmed revision")
    confirm.add_argument("--by", help="Reviewer identifier recorded separately from the original author")
    confirm.add_argument("--reason", help="Optional note explaining why the conclusion still holds")
    confirm.add_argument("--review-token", metavar="TOKEN",
                         help="Token from checkpoint list confirmation_review, required to pin changed inputs")
    resume.add_argument("--topic", help="Inspect and prepare continuation for one exact topic")
    diff.add_argument("before", metavar="BEFORE", help="Baseline checkpoint ID within this task and project")
    diff.add_argument("after", metavar="AFTER", help="Target checkpoint ID within this task and project")
    impact.add_argument("checkpoint", metavar="CHECKPOINT", help="Checkpoint ID to trace downstream dependents from")
    report.add_argument("--language", choices=("en", "ru"),
                        help="Report language; inferred from task and checkpoint text when omitted")
    report.add_argument("--expected-sha256", metavar="DIGEST",
                        help="Require the SHA-256 of the reviewed Markdown before returning or writing the report")
    report.add_argument("--output", metavar="FILE",
                        help="Write the assembled Markdown report to a new UTF-8 file")


def add_tracker_commands(commands, limit, positive_int):
    actions = commands.add_parser("tracker", help="Capture project to-dos and organize backlog tasks").add_subparsers(
        dest="action", required=True)
    listing = actions.add_parser("list", help="Browse or search a page of to-dos and tasks")
    history = actions.add_parser("history", help="Read the recorded tracker actions for a to-do or task")
    history.add_argument("id", help="Exact to-do or task ID")
    for action in (listing, history):
        action.add_argument("--project", help="Restrict results to this registered project")
        action.add_argument("--limit", type=limit, default=50, help="Maximum items to return, {range} (default: %(default)s)")
        action.add_argument("--offset", type=int, default=0, help="Start at this zero-based offset (default: %(default)s)")
    views = ("todos", "deferred", "promoted", "backlog", "planned", "in_progress", "done", "tasks", "all")
    listing.add_argument("--view", choices=views, metavar="VIEW", default="todos",
                         help="Work to include: " + ", ".join(views) + " (default: %(default)s)")
    listing.add_argument("--query", help="Look up an ID or search tracker text within the chosen view")
    listing.add_argument("--source", metavar="REF_OR_URL", help="Filter thoughts by their exact recorded origin")
    listing.add_argument("--task-id", metavar="ID", help="With --view promoted, return to-dos linked to this exact task ID")

    capture = actions.add_parser("capture", help="Save a thought in a project's To-do list")
    capture.add_argument("text", help="The thought to capture")
    capture.add_argument("--source", metavar="REF_OR_URL", help="Existing entry:, entity: or project: reference, or an HTTP(S) URL")
    add = actions.add_parser("add", help="Create a task directly in the project backlog")
    add.add_argument("text", metavar="TITLE", help="Task title")
    add.add_argument("--outcome", required=True, help="Expected result of the task")
    promote = actions.add_parser("promote", help="Turn a to-do into a task or link it to an existing task")
    target = promote.add_mutually_exclusive_group(required=True)
    target.add_argument("--outcome", help="Expected result for a new task based on this to-do")
    target.add_argument("--task-id", metavar="ID", help="ID of an existing task in this project")
    defer = actions.add_parser("defer", help="Set a to-do aside for later")
    restore = actions.add_parser("restore", help="Return a deferred to-do to the open list")
    for action in (promote, defer, restore):
        action.add_argument("todo_id", metavar="TODO_ID", help="The to-do's ID from capture or list")
    plan = actions.add_parser("plan", help="Select a backlog task for the Planned board column")
    claim = actions.add_parser("claim", help="Take a planned task and receive its private claim ID")
    finish = actions.add_parser("finish", help="Complete your claimed task and record the result")
    release = actions.add_parser("release", help="Return your claimed task to Planned")
    requeue = actions.add_parser("requeue", help="As the local operator, return an occupied task to Planned")
    for action in (plan, claim, finish, release, requeue):
        action.add_argument("task_id", metavar="TASK_ID", help="Exact ID of the enrolled project task")
    for action in (claim, finish, release, requeue):
        action.add_argument("--revision", required=True, type=positive_int, metavar="N",
                            help="Expected board revision, from the current task or claim receipt")
    for action in (finish, release):
        action.add_argument("--claim-id", required=True, metavar="ID", help="Private ID in your successful claim receipt")
    finish.add_argument("--result", required=True, help="Actual outcome to record with completion")
    finish.add_argument("--task-rules-token", metavar="TOKEN",
                        help="For a chat with task rules, pass task_rules.finish_token from rules show --task")
    finish.add_argument("--experiment", metavar="EXPERIMENT",
                        help="Include the read-only cleanup report for this experiment before completing the task")
    finish.add_argument("--checkpoint-skip", metavar="REASON",
                        help="With --experiment, explain why no checkpoint applies (one line, 1–300 characters)")
    for action in (capture, add, promote, defer, restore, plan, claim, finish, release, requeue):
        action.add_argument("--project", required=True, help="Registered project ID")
        action.add_argument("--request-id", required=True, metavar="KEY",
                            help="Unique key for this change; reuse it with identical arguments when retrying")


def _add_project_check(group):
    check = group.add_parser("check", help="Resolve a path against projects in this workspace only")
    check.add_argument("path", type=Path, help="A path inside the checkout, for example .")
    check.add_argument("--id", dest="project_id", help="Expected project ID; report a mismatch otherwise")


def _add_entry_reads(group):
    read = group.add_parser("get", help="Read one whole entry by ID")
    read.add_argument("id", help="Entry ID, for example task:ABC-123")
    read.add_argument("--history", action="store_true")
    short = group.add_parser("read", help="Read a size-limited card of one entry")
    short.add_argument("id", help="Entry ID, for example task:ABC-123")
    short.add_argument("--max-chars", type=compact.max_chars, default=6000)


def _add_recall(commands, limit):
    recall_cmd = commands.add_parser("recall", help="Answer a question with ranked excerpts and linked evidence")
    recall_cmd.add_argument("query", help=QUESTION)
    recall_cmd.add_argument("--project", help=BOOST)
    recall_cmd.add_argument("--where", help="Strict composed filter applied before shortlist and to graph results")
    recall_cmd.add_argument("--limit", type=limit, default=8)
    recall_cmd.add_argument("--max-chars", type=compact.max_chars, default=16000)
    recall_cmd.add_argument("--include-hypotheses", action="store_true")
    recall_cmd.add_argument("--include-superseded", action="store_true")
    recall_cmd.add_argument("--explain", action="store_true", help="Explain the actual retrieval stages within the output budget")
    recall_cmd.add_argument("--expect", metavar="REF", help="Diagnose one expected entry:<id> or entity:<id>; implies --explain")
    recall_cmd.add_argument("--also", action="append", metavar="TEXT",
                            help="Another wording of the same question: key terms, synonyms or the other language; up to three. Its matches are unverified candidates, never results")
    recall_cmd.add_argument("--read-order", metavar="URL",
                            help="Suggest sources to read using an eight-card shortlist and a local /v1 reranker")
    recall_cmd.add_argument("--rerank-model", metavar="NAME",
                            help="Model served by --read-order (default: bge-reranker-v2-m3)")
    recall_cmd.add_argument("--no-semantic", action="store_true",
                            help="Do not consult the semantic index even when it exists")


def build_parser(parser_class, *, limit, positive_int, scan_depth, bounded, checkpoint_only=False, only=None):
    from . import __version__
    argument_types = SimpleNamespace(limit=limit, compact=compact)

    class Tree(parser_class):
        """The parsers of one command tree; printing any page documents the
        whole tree once (cli_help.decorate)."""

    class Root(Tree):
        def format_help(self):
            from . import cli_help
            return cli_help.root_help(self)

    cli = Root(prog="richi", add_help=False, description="Richi " + __version__ + " - " + TAGLINE + ".")
    Tree.root = cli
    cli.add_argument("-w", "--workspace", metavar="NAME", help="Use this workspace for one command (see richi help workspace)")
    cli.add_argument("--project-path", type=Path, metavar="PATH",
                     help="First verify that this repository belongs to the workspace")
    cli.add_argument("--compact-json", action="store_true",
                     help="Print JSON without indentation (--max-chars measures it)")
    cli.add_argument("--chat", metavar="ID", help="Chat identity for workspace binding (agents set it automatically)")
    cli.add_argument("--db", metavar="PATH", help="Use this SQLite file (overrides environment and config)")
    cli.add_argument("--config", metavar="FILE", help="Use this JSON configuration file instead of a workspace")
    cli.add_argument("--version", action=_Version, version="Richi " + __version__, help="Print the Richi version and exit")
    cli.add_argument("-h", "--help", action="help", help="Show this help and exit")
    if only == "--version":
        return cli
    # Without a command the runtime prints a short overview instead of an error.
    commands = cli.add_subparsers(dest="command", parser_class=Tree)
    if checkpoint_only:
        add_checkpoint_commands(commands, bounded)
        return cli
    if only in ("entry", "project"):
        group = commands.add_parser(only).add_subparsers(dest="action", required=True)
        if only == "entry":
            _add_entry_reads(group)
        else:
            _add_project_check(group)
        return cli
    if only == "rules":
        from . import rules
        rules.add_commands(commands, argument_types)
        return cli
    if only == "recall":
        _add_recall(commands, limit)
        return cli
    for name, summary in LAUNCHER_COMMANDS.items():
        commands.add_parser(name, help=summary).add_argument(
            "arguments", nargs=argparse.REMAINDER, help="Parsed by the installed launcher")
    map_cmd = commands.add_parser("map", help="Open the interactive knowledge map in a browser")
    map_cmd.add_argument("action", nargs="?", choices=("serve", "stop", "restart"),
                         help="serve: run the server in this terminal instead of the background; "
                              "stop or restart: manage the map that is running")
    map_cmd.add_argument("--db", default=argparse.SUPPRESS, metavar="PATH", help="SQLite path")
    map_cmd.add_argument("--config", default=argparse.SUPPRESS, metavar="FILE", help="JSON configuration file")
    map_cmd.add_argument("--port", help="Loopback HTTP port (default: from configuration, usually 8765)")
    map_cmd.add_argument("--no-open", action="store_true", help="Launch or restart without opening a browser")
    map_cmd.add_argument("--open", action="store_true", help="Open the browser (serve and restart)")
    mcp_cmd = commands.add_parser("mcp", help="Serve the knowledge tools to an MCP client over standard input and output")
    mcp_cmd.add_argument("--tools", choices=("core", "all"), default="core",
                         help="Tools to list: the everyday ones with generic tools for the rest, or one per command (default: %(default)s)")
    commands.add_parser("init", help="Create the selected workspace's knowledge store (safe to repeat)")
    for name, action, summary, write in (
            ("project", "upsert", "Register, list and check projects in the workspace", "Create or replace projects from JSON"),
            ("entry", "put", "Read or write knowledge entries (tasks, decisions, facts...)", "Create or replace entries from JSON"),
            ("relation", "put", "Write a dependency between two projects", "Create or replace project relations from JSON")):
        group = commands.add_parser(name, help=summary).add_subparsers(dest="action", required=True)
        group.add_parser(action, help=write).add_argument("--json", required=True, metavar="FILE")
        if name == "project":
            group.add_parser("list", help="List registered projects")
            add = group.add_parser("add", help="Register an existing project folder in the selected workspace")
            add.add_argument("path", type=Path, help="Project folder, usually a repository root")
            add.add_argument("--id", dest="project_id", help="Project ID (default: the folder name)")
            add.add_argument("--name", help="Display name (default: the folder name)")
            add.add_argument("--description", default="", help="Short description of the project")
            scan = group.add_parser("scan", help="Preview or atomically register Git repositories under a directory")
            scan.add_argument("path", type=Path, help="Folder to search for Git repositories")
            scan.add_argument("--apply", action="store_true", help="Apply the complete collision-free discovery plan")
            scan.add_argument("--max-depth", type=scan_depth, default=3,
                              help="Folder levels to descend, 0-20 (default: %(default)s)")
            _add_project_check(group)
        elif name == "entry":
            _add_entry_reads(group)
    query = commands.add_parser("search", help="Lexical search over entries, with strict filters")
    query.add_argument("query", help="Words to match in IDs, titles, summaries, issue keys, tags and aliases")
    query.add_argument("--project", help="Only entries of this project")
    query.add_argument("--where", help="Strict composed filter; AND/OR/NOT, comparisons, IN, LIKE, HAS")
    ctx = commands.add_parser("context", help="Show a project with its direct relations and recent entries")
    ctx.add_argument("--project", required=True, help="Project ID")
    for command in (query, ctx):
        command.add_argument("--limit", type=limit, default=20)
        command.add_argument("--include-superseded", action="store_true")
    commands.add_parser("backup", help="Write a verified copy of the knowledge database").add_argument(
        "--output", metavar="FILE", help="New file for the copy (default: backups/ next to the database)")
    commands.add_parser("check", help="Verify database integrity, schema and foreign keys")
    from . import retrieval_tools, storage, query_tools, capabilities, rules, agent_commands, preference_review, scenario_commands
    capabilities.add_commands(commands, argument_types)
    rule_actions = rules.add_commands(commands, argument_types)
    preference_review.add_commands(rule_actions)
    scenario_commands.add_commands(commands, argument_types)
    agent_commands.add_commands(commands, argument_types)
    query_tools.add_commands(commands, argument_types)
    retrieval_tools.add_commands(commands, argument_types)
    storage.add_commands(commands, argument_types)
    _add_recall(commands, limit)
    index_cmd = commands.add_parser("search-index", help="Build or inspect the optional derived lookup index")
    index_actions = index_cmd.add_subparsers(dest="action", required=True)
    index_actions.add_parser("build", help="Build or rebuild lookup keys and filter indexes atomically")
    index_actions.add_parser("status", help="Report index availability and fallback records without writes")
    lexize_cmd = index_actions.add_parser(
        "lexize", help="Inspect query tokens, RU/EN stems, source anchors, guards and per-field lexical scores"
    )
    lexize_cmd.add_argument("query", help=QUESTION)
    lexize_cmd.add_argument("--ref", metavar="REF", help="Optional entry:<id> or entity:<id> to score against QUERY")
    lexize_cmd.add_argument("--max-chars", type=compact.max_chars, default=16000,
                            help="Maximum serialized JSON characters (2000-100000)")
    from . import semantic_index
    semantic_cmd = commands.add_parser("semantic-index", help="Optional local embedding index for labelled semantic candidates; never changes knowledge")
    semantic_actions = semantic_cmd.add_subparsers(dest="action", required=True)
    semantic_build = semantic_actions.add_parser("build", help="Embed fragments of new and changed cards through a local endpoint; first build opts in")
    semantic_build.add_argument("--endpoint", help="Local OpenAI-compatible base URL, e.g. http://127.0.0.1:1234/v1 (default: the recorded one)")
    semantic_build.add_argument("--model", help="Embedding model name at the endpoint (default: the recorded one)")
    semantic_build.add_argument("--template", choices=sorted(semantic_index.TEMPLATES),
                                help="Query/document prompt format for the model (default: recorded, else plain)")
    semantic_build.add_argument("--rebuild", action="store_true", help="Replace every vector, e.g. after changing the model or for an index built by an earlier version")
    semantic_actions.add_parser("status", help="Report semantic index settings and coverage without writes")
    semantic_questions = semantic_actions.add_parser("questions", help="Store or show the questions a card answers; they are search hints, not knowledge")
    question_mode = semantic_questions.add_mutually_exclusive_group(required=True)
    question_mode.add_argument("--json", help="UTF-8 JSON file, or - for stdin: objects with ref and questions; replaces the questions of each listed card")
    question_mode.add_argument("--ref", dest="refs", action="append", help="Show the stored questions of entry:<id> or entity:<id>; repeatable")
    semantic_actions.add_parser("drop", help="Remove the semantic index and its settings; knowledge is untouched")
    brief_cmd = commands.add_parser("brief", help="Collect task context: knowledge, changed files, source checks")
    brief_cmd.add_argument("query", help="The task or question to collect context for")
    brief_cmd.add_argument("--for-planning", action="store_true",
                           help="Use spare space for one unverified lead from similar work")
    brief_cmd.add_argument("--project", help="Recall project boost; scopes optional Git source checks and identifies a diff repository")
    brief_cmd.add_argument("--base", help="Explicit endpoint diff base; without base or --check-sources no Git operations run")
    brief_mode = brief_cmd.add_mutually_exclusive_group()
    brief_mode.add_argument("--target", help="Local target ref with --base or --check-sources (default: HEAD)")
    brief_mode.add_argument("--worktree", action="store_true", help="Compare --base with the working tree instead of --target")
    brief_cmd.add_argument("--repo", metavar="PATH", help="Linked worktree; requires --project and --base or --check-sources")
    brief_cmd.add_argument("--check-sources", action="store_true", help="Compare selected cards' Git evidence without verifying claims or updating memory")
    brief_cmd.add_argument("--check-limit", type=bounded(1, 50, "check-limit"),
                           help="Maximum source check attempts, 1-50 (default: 12); requires --check-sources")
    brief_cmd.add_argument("--limit", type=bounded(1, 50, "limit"), default=8)
    brief_cmd.add_argument("--max-chars", type=bounded(4000, 100000, "max-chars"), default=16000)
    brief_cmd.add_argument("--include-hypotheses", action="store_true")
    brief_cmd.add_argument("--include-superseded", action="store_true")
    notices = commands.add_parser("notifications", help="View workspace notifications and mark them as read")
    notice_actions = notices.add_subparsers(dest="action", required=True)
    notice_list = notice_actions.add_parser("list", help="Show active notifications, unread count and resolved history")
    notice_list.add_argument("--check-punisher", action="store_true",
                             help="Run a workspace-wide Punisher check before listing notifications")
    acknowledge = notice_actions.add_parser("read", help="Mark one notification or all active notifications as read")
    target = acknowledge.add_mutually_exclusive_group(required=True)
    target.add_argument("id", nargs="?", metavar="ID", help="Notification ID from notifications list")
    target.add_argument("--all", dest="all_active", action="store_true", help="Mark every currently active notification as read")
    punisher_cmd = commands.add_parser("punisher", help="Find stale, conflicting or oversized knowledge to review")
    punisher_cmd.add_argument("--project", help="Inspect strict membership/scope, not the connected component")
    punisher_cmd.add_argument("--limit", type=limit, default=20)
    punisher_cmd.add_argument("--offset", type=int, default=0,
                              help="Start at this zero-based finding position; use next_offset to continue (default: 0)")
    punisher_cmd.add_argument("--max-chars", type=compact.max_chars, default=16000)
    punisher_cmd.add_argument("--stale-days", type=positive_int, default=None,
                              help="Override the living_confirmed calendar TTL threshold in days (default: workspace freshness policy, 180)")
    punisher_cmd.add_argument("--summary-warn-chars", type=bounded(1, 1000000, "summary-warn-chars"), default=6000,
                              help="Review summaries longer than this many Unicode characters (1-1000000; default: 6000); a reading heuristic, not a quality limit")
    punisher_cmd.add_argument("--as-of", metavar="DATE", help="ISO date for reproducible age checks (default: today in UTC)")
    source_cmd = commands.add_parser("sources", help="Capture Git evidence, read code history, check for drift")
    source_actions = source_cmd.add_subparsers(dest="action", required=True)
    source_snapshot = source_actions.add_parser("snapshot", help="Save a new source/revision manifest without changing knowledge")
    source_snapshot.add_argument("--ref", dest="refs", action="append", help="Exact project:<id>, entry:<id> or entity:<id>; repeatable")
    source_snapshot.add_argument("--project", help="Snapshot the project's strict scope")
    source_snapshot.add_argument("--output", required=True, metavar="FILE", help="NEW manifest JSON file; existing files are never overwritten")
    source_check = source_actions.add_parser("check", help="Compare a manifest with current records, edges and local source files")
    source_check.add_argument("--manifest", required=True, metavar="FILE", help="Manifest written by sources snapshot")
    source_check.add_argument("--max-chars", type=compact.max_chars, default=16000)
    capture = source_actions.add_parser("capture", help="Capture a Git-backed source; default: observed working-copy bytes")
    capture.add_argument("--project", required=True, help="Registered repository project ID")
    capture.add_argument("--path", required=True, help="Repository-relative file path")
    capture_mode = capture.add_mutually_exclusive_group()
    capture_mode.add_argument("--rev", help="Capture committed bytes at this revision instead of the working copy")
    capture_mode.add_argument("--worktree", action="store_true", help="Capture working-copy bytes (default)")
    capture.add_argument("--repo", metavar="PATH", help="Explicit checkout of the registered repository; otherwise use --project-path, then registered repo_path")
    capture.add_argument("--output", metavar="FILE", help="NEW source JSON file for attach/show; never overwritten")
    capture.add_argument("--max-chars", type=compact.max_chars, default=16000)
    attach = source_actions.add_parser("attach", help="Append a captured source using optimistic concurrency and existing history")
    attach.add_argument("--ref", required=True, help="entry:<id>, entity:<id>, or edge:<id>")
    attach.add_argument("--json", dest="json_file", required=True, metavar="FILE", help="Captured source JSON file")
    attach.add_argument("--expected-updated-at", required=True, metavar="TIMESTAMP",
                        help="updated_at from a fresh read of the record")
    attach.add_argument("--max-chars", type=compact.max_chars, default=16000)
    git_check = source_actions.add_parser("git-check", help="Compare attached Git evidence with a chosen local revision or working copy")
    git_scope = git_check.add_mutually_exclusive_group(required=True)
    git_scope.add_argument("--ref", dest="refs", action="append", help="Record reference; repeatable")
    git_scope.add_argument("--project", help="Repository project ID referenced by source.git.repo_id")
    git_check_mode = git_check.add_mutually_exclusive_group()
    git_check_mode.add_argument("--target", default="HEAD", help="Local target ref (default: HEAD); never fetches")
    git_check_mode.add_argument("--worktree", action="store_true", help="Compare with current working-copy bytes")
    git_check.add_argument("--repo", metavar="PATH", help="Optional linked worktree of the registered repository")
    git_check.add_argument("--source", type=positive_int, metavar="N", help="Check one source in a single --ref, including legacy Git references")
    git_check.add_argument("--path", help="Changed file to check from a bare legacy commit; requires --source and one --ref")
    git_check.add_argument("--max-chars", type=compact.max_chars, default=16000)
    for action, text in (("show", "Read the recorded file content at its source revision"),
                         ("history", "Read the bounded commit history of a recorded file"),
                         ("diff", "Compare recorded bytes with a revision or the working copy"),
                         ("commit", "Read commit metadata and recorded changes")):
        operation = source_actions.add_parser(action, help=text + " without checkout")
        selection = operation.add_mutually_exclusive_group(required=True)
        selection.add_argument("--ref", help="Entry/entity/edge reference containing the source")
        if action != "commit":
            selection.add_argument("--json", dest="json_file", metavar="FILE", help="Captured source JSON file")
        operation.add_argument("--source", type=positive_int, default=1, metavar="N", help="1-based index in the full record's sources array")
        operation.add_argument("--repo", metavar="PATH", help="Optional linked worktree of the registered repository")
        operation.add_argument("--max-chars", type=compact.max_chars, default=16000)
        if action != "commit":
            operation.add_argument("--path", help="Select an available changed file from a bare legacy git:FULL_SHA source")
        if action == "history":
            operation.add_argument("--limit", type=bounded(1, 100, "limit"), default=20)
            operation.add_argument("--target", help="History ending at this local ref (default: captured commit)")
        elif action == "diff":
            comparison = operation.add_mutually_exclusive_group()
            comparison.add_argument("--target", default="HEAD", help="Local target ref (default: HEAD)")
            comparison.add_argument("--worktree", action="store_true", help="Compare with the working copy instead of --target")
    related = source_actions.add_parser("related", help="Find knowledge attached to a repository path and optional commit")
    related.add_argument("--project", required=True, help="Repository project ID")
    related.add_argument("--path", required=True, help="Exact repository-relative path")
    related.add_argument("--commit", help="Exact full commit object ID")
    related.add_argument("--limit", type=limit, default=20)
    related.add_argument("--max-chars", type=compact.max_chars, default=16000)
    impact = source_actions.add_parser("impact", help="Find recorded knowledge for changed files; direct source associations, not semantic impact")
    impact.add_argument("--project", required=True, help="Registered repository project ID")
    impact.add_argument("--repo", metavar="PATH", help="Optional linked worktree of the registered repository")
    impact.add_argument("--base", required=True, help="Local base ref; compares exact endpoints, not an inferred merge base")
    impact_mode = impact.add_mutually_exclusive_group()
    impact_mode.add_argument("--target", default="HEAD", help="Local target ref (default: HEAD)")
    impact_mode.add_argument("--worktree", action="store_true", help="Compare base with working-copy files, including non-ignored untracked files")
    impact.add_argument("--limit", type=limit, default=12)
    impact.add_argument("--max-chars", type=compact.max_chars, default=16000)
    from . import artifact_commands
    artifact_commands.add_commands(commands, limit, bounded)
    graph.add_commands(commands, limit)
    add_checkpoint_commands(commands, bounded)
    add_tracker_commands(commands, limit, positive_int)
    add_cleanup_commands(commands)
    add_sanitizer_commands(commands)
    add_freshness_commands(commands, limit, positive_int, bounded)
    from . import tool_catalog
    tool_catalog.add_commands(commands, limit)
    # Words after the first one stay words, so `richi help recall --help`
    # shows recall's page and an option there is reported by cli_help.page,
    # as the launcher's pages do; a leading -h shows this page.
    help_cmd = commands.add_parser("help", help="Show help for a command or topic",
                                   usage="%(prog)s [-h] [COMMAND|TOPIC ...]")
    help_cmd.add_argument("topic", nargs=argparse.REMAINDER, metavar="COMMAND|TOPIC",
                          help="A command path such as sources capture, or a topic such as filters")
    return cli
