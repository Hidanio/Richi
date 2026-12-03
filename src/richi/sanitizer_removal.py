"""Remove one confirmed finding using the same inventories as experiment cleanup."""
from contextlib import nullcontext
from datetime import datetime
import os
from pathlib import Path
import time

from . import agents, cleanup_claims, cleanup_inspect, cleanup_temp, cleanup_worktree
from . import sanitizer_discovery as discovery
from . import sanitizer_tasks
from .errors import MemoryError


def profile_caches():
    home = Path.home()
    base = agents._home_variable(os.environ, home, "XDG_CACHE_HOME", ".cache")
    claude = agents._home_variable(os.environ, home, "CLAUDE_CONFIG_DIR", ".claude")
    return {str(path): agent for path, agent in discovery.cache_locations(
        home, base, agents._codex_profile(os.environ, home), claude) if agent and path.is_relative_to(home)}


def eligible(row, caches):
    if not row.get("size_complete") or not row.get("directory_id"):
        return False
    if row.get("recommendation") == "review" and row.get("kind") == "worktree":
        # A disk-wide scan may run out of time for Git. The removal path checks
        # this one checkout under its registration lock before accepting it.
        try:
            modified = datetime.fromisoformat(row["last_modified"].replace("Z", "+00:00"))
        except (KeyError, AttributeError, ValueError):
            return False
        return modified.tzinfo is not None and modified.timestamp() <= time.time() - 7 * discovery.DAY
    if row.get("recommendation") != "candidate":
        return False
    if row["kind"] == "worktree":
        return True
    return row["kind"] == "cache" and row["path"] in caches and caches[row["path"]] == row.get("agent")


def process(settings, scan, path, checked_at, fingerprint):
    if scan.get("checked_at") != checked_at:
        raise MemoryError("Отчёт сменился. Откройте свежий список.")
    target = Path(path)
    removed = {Path(value) for value in scan.get("removed_paths", [])}
    row = next((item for item in scan["items"] if item["path"] == path), None)
    if not row or not eligible(row, profile_caches()) or any(p in removed for p in (target, *target.parents)):
        raise MemoryError("Этот путь недоступен для удаления из отчёта.")
    source = getattr(settings, "development_source", None) if getattr(settings, "dev", False) else None
    protected = [Path(p).resolve() for p in (source, getattr(settings, "data_dir", None), settings.database) if p]
    if (not target.is_absolute() or target.resolve(strict=True) != target or target in (Path.cwd(), *Path.cwd().parents)
            or any(p.is_relative_to(target) or target.is_relative_to(p) for p in protected)):
        raise MemoryError("Путь используется Richi или изменился после проверки.")
    scope = discovery._Scope(Path.home(), discovery._mounts(), None, [])
    worktree = row["kind"] == "worktree"
    with scope.directory(target.parent) as parent, (cleanup_claims.unclaimed(target) if worktree else nullcontext()):
        info = os.fstat(parent)
        if not worktree and (info.st_uid != os.getuid() or info.st_mode & 0o022):
            raise MemoryError("Родительский каталог кэша доступен для записи другим пользователям.")
        item = cleanup_inspect.inspect_path(target, "worktree" if worktree else "temp", deadline=time.monotonic() + 30)
        if item.get("directory_id") != row["directory_id"] or item["status"] != "ready":
            raise MemoryError("Состояние каталога изменилось или требует разбора. " + item["reason"])
        modified = item["latest_mtime"]
        if worktree:
            modified = max(modified, (Path(item["admin_dir"]) / "HEAD").stat().st_mtime)
        if modified > time.time() - 7 * discovery.DAY:
            raise MemoryError("Каталог менялся за последние семь дней. Запустите новую проверку.")
        processes = sanitizer_tasks._working_directories()
        if processes is not None and any(cwd.is_relative_to(target) for cwd, _ in processes):
            raise MemoryError("Каталог открыт как рабочая папка процесса. Завершите работу и повторите проверку.")
        if fingerprint is None:
            return {"path": path, "fingerprint": item["fingerprint"], "bytes_allocated": item["bytes_allocated"]}
        if item["fingerprint"] != fingerprint:
            raise MemoryError("Содержимое изменилось после подтверждения пути. Начните заново.")
        if worktree:
            cleanup_worktree.remove_worktree(item)
        else:
            cleanup_temp.remove_from_parent(parent, target, item)
