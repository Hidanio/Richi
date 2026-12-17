"""Hook settings for the local map. Only the installed launcher changes profiles."""

from .. import agents


_READ = object()


def handle(handler, lock, body=_READ):
    if not lock.acquire(blocking=False):
        return handler.send_data(503, {"error": "Agent settings are busy", "code": "busy"})
    try:
        if body is _READ:
            editing = handler.edit_key()
            if editing is None:
                return
        else:
            if not handler.require_edit_key():
                return
            editing = True
        status, payload = _settings(editing, body)
    finally:
        lock.release()
    return handler.send_data(status, payload)


def _settings(editing, body):
    # A dev checkout may provide the map while an older installed launcher owns setup.
    try:
        from richi_launcher.agent_setup import MapError, map_hook_change, map_hook_status
    except ImportError:
        return 503, {"error": "Update the installed launcher to manage checkpoint hooks", "code": "unsupported"}

    names = {agent.id: agent.name for agent in agents.AGENTS}
    try:
        if body is _READ:
            items = map_hook_status()
        else:
            modes = ("off", "remind", "once")
            if (not isinstance(body, dict) or set(body) != {"agent", "mode", "expected"}
                    or not isinstance(body["agent"], str) or body["agent"] not in names
                    or body["mode"] not in modes or body["expected"] not in modes):
                return 400, {"error": "Expected a built-in agent and two hook modes", "code": "invalid_request"}
            items = map_hook_change(body["agent"], body["mode"], body["expected"])
        return 200, {"editing": editing, "agents": [
            {"agent": item["agent"], "name": names[item["agent"]], "mode": item["mode"], "status": item["status"]}
            for item in items if item["agent"] in names]}
    except MapError as exc:
        status = {"invalid_request": 400, "stale": 409, "conflict": 409,
                  "not_configured": 409, "recovery_required": 409}.get(exc.code, 503)
        return status, {"error": "Check the agent setup before retrying", "code": exc.code}
    except (OSError, ValueError):
        return 503, {"error": "Checkpoint hook settings are unavailable", "code": "unavailable"}
