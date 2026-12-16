"""CLI adapters for standing rules, preference review, the project tracker and the map."""

import os


def _board_actor():
    # The launcher resolves the effective chat, including an explicit --chat.
    chat_id = os.environ.get("RICHI_CHAT_ID")
    return "chat:" + chat_id if chat_id else "human:local"


def _task_rules(conn, args, workspace, checked_project, request):
    from . import tracker
    fields = ("revision", "expected_version", "claim_id", "review_token")
    options = {key: getattr(args, key) for key in fields if getattr(args, key, None) is not None}
    project = checked_project if args.project is None else args.project
    return tracker.board_rules(conn, workspace, project, args.task, _board_actor(), args.action,
                               **options, **(request or {}))


def run_rules(conn, args, api, workspace=None, checked_project=None, unmatched_path=None, request=None):
    """Dispatch within the caller's transaction. Rule change requests are read before locking."""
    from . import agents, preference_review, rules, scenario_hooks
    if args.action in {"task-add", "task-review", "task-delete"}:
        result = _task_rules(conn, args, workspace, checked_project, request)
        result["workspace"] = workspace
        result["note"] = "For review only. Use rules show with the active claim to load instructions."
        if result["board_stage"] == "done":
            result["note"] = ("These rules are disabled. Keep them unless the user approves deleting the full "
                              "set shown for this task and version.") if result["rules"] else "No task rules remain."
        return result
    if args.action in {"show", "check"}:
        project_id = checked_project if args.project is None else args.project
        if args.action == "check":
            return rules.check_action(conn, api, workspace, project_id, args.kind, args.value, unmatched_path)
        settings = agents.read_settings()
        result = rules.show(conn, api, workspace, project_id, args.agent, unmatched_path, settings=settings)
        if args.task is not None:
            result["task_rules"] = _task_rules(conn, args, workspace, checked_project, None)
            result["note"] += (" Apply task_rules.rules only to this selected assignment. Ask about conflicts. "
                               "Check again on resume and before consequential actions. Stop applying them on "
                               "task switch, release, requeue or finish.")
            if "finish_token" in result["task_rules"]:
                result["note"] += " Pass task_rules.finish_token to tracker finish as --task-rules-token."
        elif args.revision is not None or args.claim_id is not None:
            raise api.MemoryError("Select --task together with --revision and --claim-id")
        if args.task is None and project_id and os.environ.get("RICHI_CHECKPOINT_HOOKS") != "off":
            from .checkpoint_data import context as checkpoint_context
            context = checkpoint_context.inspect(conn, project_id, os.environ.get("RICHI_CHAT_ID"))
            if context and context["task_id"]:
                result["checkpoint_reminder"] = checkpoint_context.hint(context, project_id)
        review = preference_review.notice(conn, project_id)
        if review:
            result["preference_review"] = review
        active_scn = scenario_hooks.session_start(
            conn, api, agent=result.get("agent"), project_id=project_id, entries=settings.entries
        )
        if active_scn["active_runs"] or active_scn.get("unclaimed_runs"):
            result["active_scenarios"] = {
                "runs": active_scn["active_runs"],
                "claimed_steps": active_scn["claimed_steps"],
                "blocked_steps": active_scn["blocked_steps"],
                "waiting_human": active_scn["waiting_human"],
                "agent_ready_steps": active_scn["agent_ready_steps"],
                "unclaimed_runs": active_scn["unclaimed_runs"],
                "note": active_scn["context_note"],
            }
        return result
    if args.action == "log":
        return rules.log(conn, args.id, args.entries)
    if args.action == "clear-log":
        return rules.clear_log(conn, api, args.id)
    if args.action == "list":
        return rules.listing(conn, api, workspace, global_scope=args.global_scope, project=args.project)
    if args.action == "review-preferences":
        if not 1 <= args.limit <= 10:
            raise api.MemoryError("Review limit must be between 1 and 10 entries")
        after = api.identifier(args.after, "--after") if args.after is not None else ""
        entry = api.identifier(args.entry, "--entry") if args.entry is not None else None
        if entry is not None and not entry.startswith("preference:"):
            raise api.MemoryError("--entry must name a preference: entry")
        page = preference_review.pending(conn, checked_project, all_projects=checked_project is None,
                                         limit=args.limit, after=after, entry=entry)
        return {"workspace": workspace, **page}
    settings = agents.read_settings()
    author = rules.current_author(entries=settings.entries)
    if args.action == "promote":
        return preference_review.decide(conn, args, api, checked_project, author, settings)
    return rules.change(conn, request, api, checked_project, author, settings)


def run_tracker(conn, args, checked_project=None, *, task_files=None, review_error=None):
    from . import tracker
    if args.action == "history":
        return tracker.history(conn, args.id, project=args.project or checked_project,
                               limit=args.limit, offset=args.offset)
    if args.action == "list":
        return tracker.list_items(conn, project=args.project or checked_project, view=args.view,
                                  query=args.query, limit=args.limit, offset=args.offset, task_id=args.task_id,
                                  source_ref=args.source)
    keys = ("project", "text", "request_id", "source", "todo_id", "outcome", "task_id",
            "revision", "claim_id", "result", "checkpoint_skip", "task_rules_token")
    params = {key: getattr(args, key) for key in keys if getattr(args, key, None) is not None}
    if args.action in {"claim", "finish", "release", "requeue"}:
        params["actor"] = _board_actor()
    return tracker.command(conn, args.action, params, experiment=getattr(args, "experiment", None),
                           task_files=task_files, review_error=review_error)


def run_map(args):
    # Pass explicit settings so both foreground and detached map commands use the
    # same configuration resolver. Import map modules only for map commands.
    from .memory import MemoryError
    # The background launcher validates its own flags; the foreground server has no --no-open.
    if args.action == "serve" and args.no_open:
        raise MemoryError("--no-open is only supported by richi map and richi map restart")
    argv = [args.action] if args.action in {"stop", "restart"} else []
    for flag, value in (("--db", args.db), ("--config", args.config), ("--port", args.port)):
        if value is not None:
            argv.extend((flag, str(value)))
    if args.action == "serve":
        from . import serve
        if args.open:
            argv.append("--open")
        return serve.main(argv) or 0
    from . import launch_map
    if args.no_open:
        argv.append("--no-open")
    if args.open:
        argv.append("--open")
    return launch_map.main(argv) or 0
