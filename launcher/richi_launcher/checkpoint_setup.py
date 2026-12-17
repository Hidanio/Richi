"""Plan checkpoint hooks in the same file transaction as the agent connection."""

import json
from pathlib import Path
import re
import shlex
import sys

from . import agent_adapters
from .config import ConfigError, _unique_object


EVENTS = {
    "codex": ("SessionStart", "UserPromptSubmit", "PostToolUse", "SubagentStop", "Stop", "Interrupt"),
    "claude": ("SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure",
               "SubagentStop", "Stop", "Interrupt"),
    # Cursor already has a sessionStart handler that supplies the chat identity.
    "cursor": ("beforeSubmitPrompt", "postToolUse", "postToolUseFailure", "stop", "subagentStop", "preCompact"),
    "antigravity": ("SessionStart", "PreInvocation", "PostToolUse", "Stop"),
}
GROUP = "richi-checkpoints"
SCRIPT = "checkpoint_bridge.py"
_AGENT_NAMES = "|".join(map(re.escape, EVENTS))
BRIDGE_PATH = re.compile(
    rf"""(?:^|[/\s'"])richi/(?:(?:{_AGENT_NAMES})/)?{re.escape(SCRIPT)}(?=$|[\s'";|&)<>])"""
)


def script_path(profile, agent):
    # CODEX_HOME and CLAUDE_CONFIG_DIR can legitimately be the same directory.
    return profile / "richi" / agent / SCRIPT


def permission_hint(agent):
    if agent == "codex":
        return ("In Codex, open /hooks or Settings > Hooks. Review and trust Richi's "
                "checkpoint_bridge.py commands. Codex skips new or changed commands until you trust them.")
    return ("If " + agent_adapters.get(agent).LABEL + " asks for permission, "
            "review and allow Richi's checkpoint_bridge.py commands.")


def show_notice(result):
    """Keep the next step visible below the JSON when setup runs in a terminal."""
    if (result.get("status") == "configured" and result.get("checkpoint_hooks_changed")
            and result.get("checkpoint_hooks") in ("remind", "once")
            and sys.stderr is not None and sys.stderr.isatty()):
        print(permission_hint(result["agent"]) + " Start a new chat.", file=sys.stderr)


def _entries(agent, python, script, mode, events):
    if mode == "off":
        return {}
    command = shlex.join([str(python), "-I", str(script), "--agent", agent, "--mode", mode])
    result = {}
    for event in events:
        action = {"command": command, "timeout": 3 if event == "Interrupt" else 5}
        if agent == "cursor":
            if event in {"stop", "subagentStop"}:
                action["loop_limit"] = 1
        else:
            action["type"] = "command"
            if agent == "antigravity":
                if event == "PostToolUse":
                    action = {"matcher": ".*", "hooks": [action]}
            else:
                action = {"hooks": [action]}
        result[event] = [action]
    return result


def _object(raw):
    data = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def _other_agent(command, agent):
    """Recognize a neighboring registration even with the original shared script layout."""
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    if len(args) != 7 or args[1] != "-I" or args[3] != "--agent" or args[5] != "--mode":
        return False
    other = args[4]
    path = Path(args[2]).parts
    return (other in EVENTS and other != agent and args[6] in ("once", "remind")
            and (path[-3:] == ("richi", other, SCRIPT) or path[-2:] == ("richi", SCRIPT)))


def _uses_bridge(value, agent=None):
    """Check command arguments, leaving comments and unrelated settings alone."""
    if isinstance(value, list):
        return any(_uses_bridge(item, agent) for item in value)
    if not isinstance(value, dict):
        return False
    command = value.get("command")
    if isinstance(command, str) and SCRIPT in command:
        if agent and _other_agent(command, agent):
            return False
        # A shell wrapper may quote the whole invocation as one argument.
        if BRIDGE_PATH.search(command):
            return True
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            if any(BRIDGE_PATH.search(str(Path(arg))) for arg in lexer):
                return True
        except ValueError:
            return True
    return any(_uses_bridge(item, agent) for item in value.values())


def _merge(data, agent, old, new, preserved):
    # First detach only the exact managed entries. Never adopt another
    # installation's script or append a duplicate of an edited registration.
    indices = {}
    if agent == "antigravity":
        if old and data.pop(GROUP, None) != old:
            raise ValueError("managed checkpoint hook group was edited or removed")
        if GROUP in data:
            raise ValueError("another hook owns " + GROUP)
        hooks = data
    else:
        if agent == "cursor":
            version = data.setdefault("version", 1)
            if type(version) is not int or version != 1:
                raise ValueError("unsupported Cursor hooks version")
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("hooks must be an object")
        for event, (entry,) in old.items():
            group = hooks.get(event)
            if not isinstance(group, list) or group.count(entry) != 1:
                raise ValueError("managed " + event + " checkpoint hook was edited, removed or duplicated")
            indices[event] = group.index(entry)
            group.pop(indices[event])
            if not group and event not in preserved:
                del hooks[event]
    if _uses_bridge(hooks, agent):
        raise ValueError("unmanaged Richi checkpoint hook already exists")
    # Codex, Cursor and Antigravity use incompatible layouts for hooks.json.
    # Refuse a new collision, but allow an existing owner to turn theirs off.
    if new and not old and agent != "claude" and _uses_bridge(data):
        raise ValueError("another agent uses this hooks.json for checkpoints. "
                         "Choose separate profiles or use --checkpoint-hooks off")
    if agent == "antigravity":
        if new:
            data[GROUP] = new
    else:
        for event, (entry,) in new.items():
            group = hooks.setdefault(event, [])
            if not isinstance(group, list):
                raise ValueError(event + " must be an array")
            group.insert(indices.get(event, len(group)), entry)
        if not hooks and "hooks" not in preserved:
            del data["hooks"]


def _encoded(data):
    return (json.dumps(data, indent=2, allow_nan=False) + "\n").encode()


def _check_unowned(agent, settings, receipt, files):
    value = files.snapshot(settings)
    if value["kind"] == "absent":
        return
    if value["kind"] != "file":
        raise ConfigError("Cannot verify checkpoint hooks without a regular file at " + str(settings))
    raw = files.contents(value)
    try:
        data = _object(raw)
        registered = _uses_bridge(data if agent == "antigravity" else data.get("hooks"), agent)
    except (ValueError, RecursionError):
        registered = SCRIPT.encode() in raw
    if registered:
        raise ConfigError("Unmanaged checkpoint hook in " + str(settings) +
                          ". Restore the matching receipt " + str(receipt) +
                          " or review the registration before continuing. No hooks were removed.")


def plan(ctx, agent, current, operations, *, files, requested=None, status=False):
    """Keep hook ownership separate from the rollback-compatible agent manifest."""
    if agent not in EVENTS:
        if requested:
            raise ConfigError("Checkpoint hooks are unavailable for " + agent)
        return {}, operations
    result = {"agent": agent, "scope": "user", "checkpoint_hooks": "off",
              "previous_checkpoint_hooks": "off", "events": [], "changes": []}
    if not current and status:
        return dict(result, status="not_configured"), operations
    adapter = agent_adapters.get(agent)
    if current and agent == "codex" and (requested == "off" or status):
        # Even shadowed instructions must not prevent disabling an installed hook.
        profile = files.safe_path(adapter.profile_dir() / "hooks.json").parent
        if Path(current["instructions"]).parent != profile:
            raise ConfigError("Setup belongs to another CODEX_HOME; use its original profile")
    else:
        profile, _, _ = adapter.paths(current)
    settings = profile / ("settings.json" if agent == "claude" else "hooks.json")
    python = Path(ctx["original_prefix"]) / "bin/python"
    root = Path(ctx["root"])
    receipt = root / ("checkpoint-hooks-" + agent + ".json")
    ownership = files.snapshot(receipt)
    if ownership["kind"] == "absent":
        if status or requested == "off" or (current and not requested):
            # Legacy connections have no receipt. A restored profile can also
            # have active commands but no receipt to prove ownership.
            _check_unowned(agent, settings, receipt, files)
            return dict(result, status="disabled" if status else "planned"), operations
    elif not current:
        raise ConfigError("Checkpoint hooks already exist for an unregistered agent: " + agent)

    # Claude and Cursor already staged their session starter in this file.
    # Merge into that version, keeping the original snapshot for rollback.
    staged = next((op for op in operations if op["path"] == str(settings)), None)
    before = staged["after"] if staged else files.snapshot(settings)
    try:
        record = {} if ownership["kind"] == "absent" else _object(files.contents(ownership))
        raw = b"{}" if before["kind"] == "absent" else files.contents(before)
        data = _object(raw)
        preserved = record.get("preserved")
        # A later release may add or remove events. Match the set that was
        # actually installed before writing the new registrations.
        events = record.get("events", [])
        version = 2 if ownership["kind"] == "absent" else record.get("format_version")
        if ownership["kind"] != "absent" and (
                type(version) is not int or version not in (1, 2)
                or record.get("settings") != str(settings)
                or not isinstance(events, list) or not events
                or not all(isinstance(e, str) and e.isidentifier() for e in events)
                or len(set(events)) != len(events)
                or not isinstance(preserved, list) or not all(isinstance(k, str) for k in preserved)
                or record.get("mode") not in ("remind", "once")
                or not isinstance(record.get("script_sha256"), str)
                or not isinstance(record.get("created_settings"), bool)):
            raise ValueError("invalid checkpoint hook ownership record")
        # Continue managing an earlier installation at its recorded layout.
        script = profile / "richi" / SCRIPT if version == 1 else script_path(profile, agent)
        mode = record.get("mode", "off")
        created = record.get("created_settings", before["kind"] == "absent")
        old = _entries(agent, python, script, mode, events)
        target = mode if status else requested or (mode if current else "remind")
        new = _entries(agent, python, script, target, EVENTS[agent])
        # Empty lists and an empty hooks object can belong to the user.
        hooks = data.get("hooks")
        if preserved is None:
            preserved = ["hooks"] if isinstance(hooks, dict) else []
        if isinstance(hooks, dict):
            preserved.extend(e for e in new if e not in old and e in hooks and e not in preserved)
        _merge(data, agent, old, new, preserved)
        encoded = _encoded(data)
        if not new and created and not data:
            after = {"kind": "absent"}
        elif not (old or new) or data == _object(raw):
            after = before
        else:
            after = files.file_value(encoded, before.get("mode", 0o600))
    except (ValueError, RecursionError) as exc:
        raise ConfigError("Cannot safely merge checkpoint hooks in " + str(settings) + ": " + str(exc)) from exc

    # A previous seed may not contain the bridge module. A standalone copy
    # uses its permanent Python and delegates to the active Richi release.
    if new and not python.is_file():
        raise ConfigError("The permanent Richi Python interpreter is missing")
    bridge = Path(__file__).with_name(SCRIPT).read_bytes() if new else b""
    script_op = files.managed_file(script, bridge, expected=record.get("script_sha256"),
                                   label="Richi checkpoint bridge")
    owner = {"kind": "absent"}
    if new:
        owner = files.file_value(_encoded({"format_version": version, "settings": str(settings),
                                           "created_settings": created, "mode": target, "preserved": preserved,
                                           "events": list(new), "script_sha256": files.digest(bridge)}))
    else:
        script_op["after"] = {"kind": "absent"}
    settings_op = files.change(settings, after, before=staged["before"] if staged else before)
    ops = [op for op in operations if op is not staged]
    ops.extend([script_op, settings_op] if new else [settings_op, script_op])
    ops.append(files.change(receipt, owner, before=ownership))
    changes = [op["path"] for op in ops if op["before"] != op["after"]]
    result.update(previous_checkpoint_hooks=mode, checkpoint_hooks=target,
                  settings=str(settings), script=str(script), changes=changes,
                  events=list(old if status else new), backups=str(root / "setup-backups"))
    if status:
        return dict(result, status="repair_required" if changes else "configured"), ops
    # A session hook can change in the same file without affecting checkpoint commands.
    result["checkpoint_hooks_changed"] = old != new or script_op["before"] != script_op["after"]
    result["next_step"] = "Start a new chat to pick up the configuration."
    return dict(result, status="planned"), ops
