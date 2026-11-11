"""Plan user-scoped MCP server registration in the same file transaction as setup."""

import json
import os
from pathlib import Path
import re

from . import agent_adapters
from .config import ConfigError, _unique_object

AGENTS = ("codex", "claude", "cursor", "antigravity")
MODES = ("off", "core", "all")
SERVER_NAME = "richi"
TOML_START = b"# richi:mcp:start"
TOML_END = b"# richi:mcp:end"
_TOML_HEADER_RE = re.compile(
    r"""^\[\[?\s*mcp_servers\s*\.\s*(?:richi|"richi"|'richi')(?:\s*\..+)?\s*\]?\]\s*$"""
)
_TOML_DOTTED_RE = re.compile(
    r"""^mcp_servers\s*\.\s*(?:richi|"richi"|'richi')(?:\s*\..+)?\s*="""
)
_TOML_MCP_TABLE_RE = re.compile(r"""^\[\[?\s*mcp_servers\s*\]?\]\s*$""")
_TOML_RICHI_KEY_RE = re.compile(r"""^(?:richi|"richi"|'richi')(?:\s*\..+)?\s*=""")


def _toml_reader():
    try:
        import tomllib
        return tomllib
    except ImportError:  # Python 3.9 and 3.10
        try:
            from pip._vendor import tomli
            return tomli
        except ImportError:
            return None


def settings_path(profile, agent, *, files=None):
    """User-level MCP configuration file for AGENT."""
    home = Path.home().resolve()
    if agent == "codex":
        target = Path(profile) / "config.toml"
    elif agent == "claude":
        raw_env = os.environ.get("CLAUDE_CONFIG_DIR")
        custom_env = bool(raw_env) and (
            (files.safe_path(Path(raw_env).expanduser() / "CLAUDE.md").parent if files is not None
             else Path(raw_env).expanduser().resolve()) != home / ".claude"
        )
        use_home = Path(profile) == home / ".claude" and not custom_env
        target = (home if use_home else Path(profile)) / ".claude.json"
    elif agent == "cursor":
        target = Path(profile) / "mcp.json"
    elif agent == "antigravity":
        target = Path(profile) / "mcp_config.json"
    else:
        raise ConfigError("MCP setup is unavailable for " + str(agent))
    return files.safe_path(target) if files is not None else target


def receipt_path(root, agent):
    return Path(root) / ("mcp-setup-" + agent + ".json")


def _args(mode):
    if mode == "core":
        return ["mcp"]
    if mode == "all":
        return ["mcp", "--tools", "all"]
    return None


def _json_entry(agent, command, mode):
    args = _args(mode)
    if args is None:
        return None
    if agent == "claude":
        return {"type": "stdio", "command": str(command), "args": args}
    return {"command": str(command), "args": args}


def _toml_block(command, mode):
    args = _args(mode)
    if args is None:
        return None
    lines = [
        TOML_START.decode("ascii"),
        "[mcp_servers." + SERVER_NAME + "]",
        "command = " + json.dumps(str(command), ensure_ascii=False),
        "args = [" + ", ".join(json.dumps(arg, ensure_ascii=False) for arg in args) + "]",
        TOML_END.decode("ascii"),
    ]
    return "\n".join(lines).encode("utf-8")


def _object(raw):
    data = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def _encoded(data):
    return (json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def _strip_toml_comment(line):
    quote = None
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote is not None:
            if char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ('"', "'"):
            quote = char
        elif char == "#":
            return line[:index]
    return line


def _fallback_toml_has_richi(text):
    in_mcp_table = False
    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("["):
            if _TOML_HEADER_RE.match(line):
                return True
            in_mcp_table = bool(_TOML_MCP_TABLE_RE.match(line))
            continue
        if _TOML_DOTTED_RE.match(line):
            return True
        if in_mcp_table and _TOML_RICHI_KEY_RE.match(line):
            return True
    return False


def _toml_has_richi(raw):
    text = raw.decode("utf-8")
    if not text.strip():
        return False
    reader = _toml_reader()
    if reader is not None:
        parsed = reader.loads(text)
        servers = parsed.get("mcp_servers")
        if servers is not None and not isinstance(servers, dict):
            raise ValueError("mcp_servers must be a TOML table")
        return isinstance(servers, dict) and SERVER_NAME in servers
    return _fallback_toml_has_richi(text)


def _merge_toml(raw, old_sha256, old_command, old_mode, new_block, command, mode, files):
    raw_text = raw.decode("utf-8")
    starts, ends = raw.count(TOML_START), raw.count(TOML_END)
    if starts != ends or starts > 1:
        raise ValueError("malformed or duplicate Richi MCP block")
    reader = _toml_reader()
    if old_sha256 is not None:
        if starts != 1:
            raise ValueError("managed Richi MCP block was edited or removed")
        a = raw.index(TOML_START)
        b = raw.index(TOML_END) + len(TOML_END)
        if b <= a or files.digest(raw[a:b]) != old_sha256:
            raise ValueError("managed Richi MCP block was edited or removed")
        before_part, after_part = raw[:a], raw[b:]
        if reader is not None:
            parsed_before = reader.loads(raw_text)
            servers_before = parsed_before.get("mcp_servers")
            expected_before = {"command": str(old_command), "args": _args(old_mode)}
            if not isinstance(servers_before, dict) or servers_before.get(SERVER_NAME) != expected_before:
                raise ValueError("content after Richi MCP block attaches to [mcp_servers.richi]; "
                                 "place root keys before table headers")
        else:
            for raw_line in after_part.decode("utf-8").splitlines():
                stripped = _strip_toml_comment(raw_line).strip()
                if stripped:
                    if not stripped.startswith("["):
                        raise ValueError("content after Richi MCP block attaches to [mcp_servers.richi]; "
                                         "place root keys before table headers")
                    break
        if after_part.startswith(b"\r\n"):
            after_trimmed = after_part[2:]
        elif after_part.startswith(b"\n"):
            after_trimmed = after_part[1:]
        else:
            after_trimmed = after_part
        if not after_trimmed.strip() and before_part.endswith(b"\n\n"):
            without = before_part[:-1] + after_trimmed
        elif not after_trimmed.strip() and before_part.endswith(b"\r\n\r\n"):
            without = before_part[:-2] + after_trimmed
        else:
            without = before_part + after_trimmed
    else:
        if starts or ends:
            raise ValueError("unmanaged Richi MCP block already exists")
        without = raw
    if _toml_has_richi(without):
        raise ValueError("unmanaged richi MCP server already exists")
    if new_block is None:
        return without
    if old_sha256 is not None:
        merged = raw[:a] + new_block + raw[b:]
    else:
        sep = b"" if not without or without.endswith(b"\n\n") else b"\n" if without.endswith(b"\n") else b"\n\n"
        merged = without + sep + new_block + b"\n"
    if reader is not None:
        parsed = reader.loads(merged.decode("utf-8"))
        servers = parsed.get("mcp_servers")
        expected = {"command": str(command), "args": _args(mode)}
        if not isinstance(servers, dict) or servers.get(SERVER_NAME) != expected:
            raise ValueError("content after Richi MCP block attaches to [mcp_servers.richi]; "
                             "place root keys before table headers")
    return merged


def _merge_json(raw, old_entry, new_entry, preserved):
    data = _object(raw) if raw else {}
    servers = data.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        raise ValueError("mcpServers must be an object")
    if old_entry is not None:
        if not isinstance(servers, dict) or servers.get(SERVER_NAME) != old_entry:
            raise ValueError("managed richi MCP server entry was edited or removed")
        del servers[SERVER_NAME]
    elif isinstance(servers, dict) and SERVER_NAME in servers:
        raise ValueError("unmanaged richi MCP server already exists")
    if new_entry is not None:
        data.setdefault("mcpServers", {})[SERVER_NAME] = new_entry
    elif isinstance(servers, dict) and not servers and "mcpServers" not in preserved:
        data.pop("mcpServers", None)
    return data


def _detect_unowned(agent, settings, files, *, strict=False):
    value = files.snapshot(settings)
    if value["kind"] == "absent":
        return False
    if value["kind"] != "file":
        if strict:
            raise ConfigError("Cannot verify MCP configuration without a regular file at " + str(settings))
        return False
    raw = files.contents(value)
    if agent == "codex":
        if TOML_START in raw or TOML_END in raw:
            return True
        try:
            return _toml_has_richi(raw)
        except (UnicodeError, ValueError):
            if strict:
                return SERVER_NAME.encode("ascii") in raw
            return False
    try:
        data = _object(raw)
        servers = data.get("mcpServers")
        return isinstance(servers, dict) and SERVER_NAME in servers
    except (UnicodeError, ValueError, RecursionError):
        if strict:
            return b'"richi"' in raw
        return False


def _check_unowned(agent, settings, receipt, files):
    if _detect_unowned(agent, settings, files, strict=True):
        raise ConfigError("Unmanaged richi MCP server in " + str(settings) +
                          ". Restore the matching receipt " + str(receipt) +
                          " or remove the manual richi entry before continuing. No MCP settings were removed.")


def plan(ctx, agent, current, operations, *, files, requested=None, status=False, command=None):
    """Plan or inspect user-scoped MCP registration without touching agent-setup.json."""
    if agent not in AGENTS:
        if requested:
            raise ConfigError("MCP setup is unavailable for " + str(agent))
        return {}, operations
    result = {"agent": agent, "scope": "user", "mcp": "off", "previous_mcp": "off", "changes": []}
    if not current and status:
        return dict(result, status="not_configured"), operations
    adapter = agent_adapters.get(agent)
    if current and agent == "codex" and (requested == "off" or status):
        profile = files.safe_path(adapter.profile_dir() / "config.toml").parent
        if Path(current["instructions"]).parent != profile:
            raise ConfigError("Setup belongs to another CODEX_HOME; use its original profile")
    else:
        profile, _, _ = adapter.paths(current)
    settings = settings_path(profile, agent, files=files)
    root = Path(ctx["root"])
    receipt = receipt_path(root, agent)
    ownership = files.snapshot(receipt)
    cli_command = str(command or (current.get("command") if current else Path.home().resolve() / ".local/bin/richi"))

    if ownership["kind"] == "absent":
        if status or not requested:
            unmanaged = _detect_unowned(agent, settings, files, strict=False)
            mode_label = "unmanaged" if unmanaged else "off"
            out = dict(result, mcp=mode_label, previous_mcp=mode_label,
                       status="disabled" if status and not unmanaged else ("unmanaged" if status else "planned"))
            if unmanaged:
                out["mcp_settings"] = str(settings)
            return out, operations
        if requested == "off":
            _check_unowned(agent, settings, receipt, files)
            return dict(result, mcp_settings=str(settings), mcp_changed=False, status="planned"), operations
    elif not current:
        raise ConfigError("MCP configuration already exists for an unregistered agent: " + agent)

    staged = next((op for op in operations if op["path"] == str(settings)), None)
    before = staged["after"] if staged else files.snapshot(settings)
    try:
        record = {} if ownership["kind"] == "absent" else _object(files.contents(ownership))
        raw = b"" if before["kind"] == "absent" else files.contents(before)
        if ownership["kind"] != "absent":
            version = record.get("format_version")
            rec_mode = record.get("mode")
            rec_cmd = record.get("command")
            preserved = record.get("preserved", [])
            valid = (
                type(version) is int and version == 1
                and record.get("settings") == str(settings)
                and rec_mode in ("core", "all")
                and isinstance(rec_cmd, str) and bool(rec_cmd)
                and isinstance(record.get("created_settings"), bool)
                and isinstance(preserved, list) and all(isinstance(k, str) for k in preserved)
            )
            if agent == "codex":
                valid = valid and isinstance(record.get("block_sha256"), str) and len(record["block_sha256"]) == 64
            if not valid:
                raise ValueError("invalid MCP setup ownership record")
        else:
            preserved = None
        mode = record.get("mode", "off")
        old_cmd = record.get("command", cli_command)
        created = record.get("created_settings", before["kind"] == "absent")
        target = mode if status else requested or (mode if current else "off")
        active = target in ("core", "all")

        if agent == "codex":
            old_sha = record.get("block_sha256") if ownership["kind"] != "absent" else None
            if old_sha is not None and old_sha != files.digest(_toml_block(old_cmd, mode)):
                raise ValueError("corrupted MCP setup receipt digest")
            new_block = _toml_block(cli_command, target)
            merged_bytes = _merge_toml(raw, old_sha, old_cmd, mode, new_block, cli_command, target, files)
            if not active and created and not merged_bytes.strip():
                after = {"kind": "absent"}
            elif merged_bytes == raw and before["kind"] != "absent":
                after = before
            else:
                after = files.file_value(merged_bytes, before.get("mode", 0o600))
            preserved = []
            new_sha = files.digest(new_block) if new_block is not None else None
        else:
            initial_obj = _object(raw) if raw else {}
            if preserved is None:
                preserved = ["mcpServers"] if isinstance(initial_obj.get("mcpServers"), dict) else []
            old_entry = _json_entry(agent, old_cmd, mode) if ownership["kind"] != "absent" else None
            new_entry = _json_entry(agent, cli_command, target)
            data = _merge_json(raw, old_entry, new_entry, preserved)
            encoded = _encoded(data)
            if not active and created and not data:
                after = {"kind": "absent"}
            elif before["kind"] != "absent" and data == initial_obj:
                after = before
            else:
                after = files.file_value(encoded, before.get("mode", 0o600))
            new_sha = None
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ConfigError("Cannot safely merge MCP settings in " + str(settings) + ": " + str(exc)) from exc

    owner = {"kind": "absent"}
    if active:
        receipt_body = {
            "format_version": 1,
            "settings": str(settings),
            "created_settings": created,
            "mode": target,
            "command": cli_command,
            "preserved": preserved,
        }
        if new_sha is not None:
            receipt_body["block_sha256"] = new_sha
        owner = files.file_value(_encoded(receipt_body))
    settings_op = files.change(settings, after, before=staged["before"] if staged else before)
    ops = [op for op in operations if op is not staged]
    ops.append(settings_op)
    ops.append(files.change(receipt, owner, before=ownership))
    changes = [op["path"] for op in ops if op["before"] != op["after"]]
    result.update(
        previous_mcp=mode,
        mcp=target,
        mcp_settings=str(settings),
        changes=changes,
        backups=str(root / "setup-backups"),
    )
    if status:
        return dict(result, status="repair_required" if changes else "configured"), ops
    result["mcp_changed"] = (mode != target or old_cmd != cli_command or settings_op["before"] != settings_op["after"])
    return dict(result, status="planned"), ops
