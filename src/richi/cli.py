"""CLI adapters for the map process and the project tracker."""

import os


def run_tracker(conn, args, checked_project=None):
    from . import tracker
    if args.action == "history":
        return tracker.history(conn, args.id, project=args.project or checked_project,
                               limit=args.limit, offset=args.offset)
    if args.action == "list":
        return tracker.list_items(conn, project=args.project or checked_project, view=args.view,
                                  query=args.query, limit=args.limit, offset=args.offset, task_id=args.task_id,
                                  source_ref=args.source)
    keys = ("project", "text", "request_id", "source", "todo_id", "outcome", "task_id",
            "revision", "claim_id", "result")
    params = {key: getattr(args, key) for key in keys if getattr(args, key, None) is not None}
    if args.action in {"claim", "finish", "release", "requeue"}:
        # The installed launcher resolves the effective chat, including --chat.
        # Keep its namespace distinct from the local operator.
        chat_id = os.environ.get("RICHI_CHAT_ID")
        params["actor"] = "chat:" + chat_id if chat_id else "human:local"
    return tracker.command(conn, args.action, params)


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
