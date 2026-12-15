"""Read and validate installation ownership and file snapshots before a transaction."""
import base64
import json
import os
import re
from pathlib import Path
import stat

import richi_bootstrap as bootstrap
from .config import ConfigError

MARKER = ".richi-first-install.json"
MAX_FILE = 1024 * 1024


def sync_directory(directory):
    descriptor = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def retry_cache_change(scan):
    """Retry a read-only scan when a concurrent import finishes a cache write."""
    for attempt in range(2):
        try:
            return scan()
        except FileNotFoundError as exc:
            path = Path(exc.filename or "")
            if (path.parent.name != "__pycache__" or not re.fullmatch(
                    r".+\.cpython-[0-9]+(?:\.opt-[0-9]+)?\.pyc(?:\.[0-9]{1,20})?", path.name)):
                raise
            if attempt:
                raise InstallationBusy("Python bytecode cache is changing. Retry the update") from exc


def tree_entries(root):
    """Report every entry or fail before recursive removal. Never follow links."""
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                pending.append(path)
            yield path, mode


def walk_for_sync(prefix):
    """A skipped directory would leave the published tree only partly durable."""
    def failed(error):
        raise error
    return os.walk(prefix, topdown=False, onerror=failed)


def sync_environment(prefix):
    """Persist a newly staged environment before state.json can select it."""
    for directory, _, filenames in walk_for_sync(prefix):
        for name in filenames:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            if not path.is_file():
                raise ConfigError("Unexpected entry in staged environment: " + str(path))
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
        sync_directory(directory)
    sync_directory(prefix.parent)


def safe_path(path):
    path = Path(os.path.abspath(os.path.expanduser(str(path))))
    if any(ord(c) < 32 or ord(c) == 127 for c in str(path)):
        raise ConfigError("Setup paths cannot contain control characters")
    if path.parent.resolve() != path.parent:
        raise ConfigError("Setup refuses symlinked parent directories: " + str(path))
    return path


def snapshot(path):
    path = safe_path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"kind": "absent"}
    if stat.S_ISLNK(info.st_mode):
        return {"kind": "link", "target": os.readlink(path)}
    if stat.S_ISDIR(info.st_mode):
        return {"kind": "directory", "device": info.st_dev, "inode": info.st_ino}
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
        raise ConfigError("Setup requires a regular file of at most 1 MiB: " + str(path))
    return {"kind": "file", "data": base64.b64encode(path.read_bytes()).decode("ascii"),
            "mode": stat.S_IMODE(info.st_mode)}


def file_value(data, mode=0o600):
    if len(data) > MAX_FILE:
        raise ConfigError("Setup output exceeds 1 MiB")
    return {"kind": "file", "data": base64.b64encode(data).decode("ascii"), "mode": mode}


def contents(value):
    if value["kind"] == "absent":
        return b""
    if value["kind"] != "file":
        raise ConfigError("Instruction and shell files must be regular files; symlinks are not overwritten")
    return base64.b64decode(value["data"], validate=True)


def change(path, after, *, before=None):
    path = safe_path(path)
    return {"path": str(path), "before": snapshot(path) if before is None else before, "after": after}


def installer_owner(prefix):
    path = prefix / MARKER
    try:
        raw = contents(snapshot(path))
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get("format_version") != 1
                or value.get("prefix") != str(prefix) or not isinstance(value.get("phase"), str)
                or value.get("phase") not in {"creating", "installed", "configured"}):
            raise ValueError("invalid owner")
        return value
    except (ValueError, TypeError, OSError) as exc:
        raise ConfigError("Existing environment was not created by this installer; preserved it: " + str(prefix)
                          + ". Use its richi setup command or choose an empty --prefix") from exc


def generation_owner(ctx, generation):
    return {"format_version": 1, "original_prefix": ctx["original_prefix"], "root": ctx["root"],
            "generation": generation, "kind": "seed" if generation == "seed" else "release"}


def verify_owner(ctx, generation, prefix):
    marker = prefix / bootstrap.OWNER_FILE
    if prefix.is_symlink() or marker.is_symlink() or bootstrap._object(marker) != generation_owner(ctx, generation):
        raise ConfigError("Refusing to remove an environment without matching Richi ownership: " + str(prefix))
    expected = Path(ctx["original_prefix"]) if generation == "seed" else Path(ctx["root"]) / "versions" / generation
    if prefix != expected or prefix.resolve() != expected:
        raise ConfigError("Refusing to remove an environment outside the managed installation")


class InstallationBusy(Exception):
    """Another process owns the installation mutation lock."""
