"""Remove one confirmed finding using the same inventories as experiment cleanup."""
from contextlib import nullcontext
import os
from pathlib import Path
import time

from . import agents, cleanup, cleanup_claims, cleanup_inspect, cleanup_temp, cleanup_worktree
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
    if row.get("recommendation") != "candidate":
        return False
    if row["kind"] == "worktree":
        return True
    return row["kind"] == "cache" and row["path"] in caches and caches[row["path"]] == row.get("agent")


def trashable(row):
    return (row.get("recommendation") == "review" and bool(row.get("directory_id"))
            and row.get("kind") in {"cache", "workspace", "temporary_repo", "worktree"})


def process(settings, scan, path, checked_at, fingerprint, *, trash=False, before_change):
    if scan.get("checked_at") != checked_at:
        raise MemoryError("Отчёт сменился. Откройте свежий список.")
    target = Path(path)
    removed = {Path(value) for key in ("removed_paths", "trashed_paths") for value in scan.get(key, [])}
    row = next((item for item in scan["items"] if item["path"] == path), None)
    allowed = row and (trashable(row) if trash else eligible(row, profile_caches()))
    if not allowed or any(p in removed for p in (target, *target.parents)):
        raise MemoryError("Этот путь недоступен для удаления из отчёта.")
    source = getattr(settings, "development_source", None) if getattr(settings, "dev", False) else None
    protected = [Path(p).resolve() for p in (source, getattr(settings, "data_dir", None), settings.database) if p]
    if (not target.is_absolute() or target.resolve(strict=True) != target or target in (Path.cwd(), *Path.cwd().parents)
            or any(p.is_relative_to(target) or target.is_relative_to(p) for p in protected)):
        raise MemoryError("Путь используется Richi или изменился после проверки.")
    if target in (Path.home(), *Path.home().parents) or discovery._chat_area(target, Path.home()) == "outputs":
        raise MemoryError("Папка пользователя или сохранённые результаты защищены от очистки.")
    scope = discovery._Scope(Path.home(), discovery._mounts(), None, [])
    worktree = row["kind"] == "worktree"
    with cleanup.outside_experiments(settings, target), scope.directory(target.parent) as parent, \
            (cleanup_claims.unclaimed(target) if worktree else nullcontext()):
        processes = sanitizer_tasks._working_directories()
        if processes is None:
            raise MemoryError("Не удалось проверить рабочие папки процессов. Повторите проверку перед удалением.")
        if any(cwd.is_relative_to(target) for cwd, _ in processes):
            raise MemoryError("Каталог открыт как рабочая папка процесса. Завершите работу и повторите проверку.")
        if trash:
            from . import sanitizer_trash

            return sanitizer_trash.move(target, row["kind"], parent, row["directory_id"], before_change=before_change)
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
        if fingerprint is None:
            return {"path": path, "fingerprint": item["fingerprint"], "bytes_allocated": item["bytes_allocated"]}
        if item["fingerprint"] != fingerprint:
            raise MemoryError("Содержимое изменилось после подтверждения пути. Начните заново.")
        if worktree:
            cleanup_worktree.remove_worktree(item, before_change=before_change)
        else:
            cleanup_temp.remove_from_parent(parent, target, item, before_change=before_change)
