"""Workspace-local disk checks, saved threshold alerts and opt-in native notifications."""
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import shutil

from . import cleanup, private_files, sanitizer_schedule
from .errors import MemoryError


GB = 1_000_000_000
MAX_ROWS = 100
MAX_DISK_ROWS = 1000


def _path(settings):
    return settings.database.with_name(settings.database.name + ".sanitizer.json")


def status(settings):
    """Return the last saved check without starting a scan or contacting the GUI."""
    try:
        state = json.loads(_path(settings).read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {"enabled": False, "min_free_bytes": 20 * GB, "leftover_bytes": 5 * GB,
                 "last_check": None, "alert": None}
    except (OSError, ValueError) as exc:
        raise MemoryError("Cannot read sanitizer settings: " + str(exc)) from exc
    state.setdefault("disk_scan", None)
    return dict(state, workspace=settings.workspace)


def _save(settings, state):
    private_files.replace(_path(settings), json.dumps(state, sort_keys=True))


def configure(settings, *, enabled=None, min_free_bytes=None, leftover_bytes=None):
    if enabled is not None and type(enabled) is not bool:
        raise MemoryError("Expected a boolean for enabled")
    updates = {"min_free_bytes": min_free_bytes, "leftover_bytes": leftover_bytes}
    if any(v is not None and (type(v) is not int or v < 0) for v in updates.values()):
        raise MemoryError("Sanitizer thresholds must be nonnegative integer byte counts")
    with private_files.locked(_path(settings)):
        state = status(settings)
        state.update({k: v for k, v in updates.items() if v is not None})
        previous_enabled = state["enabled"]
        if enabled is not None and (enabled or previous_enabled):
            state["schedule"] = sanitizer_schedule.set_enabled(settings, enabled)
        if enabled is not None:
            state["enabled"] = enabled
        try:
            _save(settings, state)
        except OSError:
            if enabled is not None and enabled != previous_enabled:
                sanitizer_schedule.set_enabled(settings, previous_enabled)
            raise
        return state


def _allocated(items, hardlinks=None):
    """Count non-overlapping roots and, when measured, blocks released with their last link."""
    counted, total = set(), 0
    linked_files = {}
    for item in sorted(items, key=lambda row: len(Path(row["path"]).parts)):
        path = Path(item["path"])
        if item["bytes_allocated"] and path not in counted and counted.isdisjoint(path.parents):
            total += item["bytes_allocated"]
            counted.add(path)
            if hardlinks:
                for inode, (blocks, nlink, entries) in hardlinks.get(item["path"], {}).items():
                    total -= blocks
                    prior = linked_files.get(inode)
                    linked_files[inode] = (blocks, nlink, entries + (prior[2] if prior else 0))
    total += sum(blocks for blocks, nlink, entries in linked_files.values() if entries == nlink)
    return total


def _measure(settings, registered_paths=None):
    usage = shutil.disk_usage(settings.database.parent)
    try:
        observed, errors = cleanup.workspace_inventory(settings)
    except (MemoryError, OSError, ValueError) as exc:
        # A denied folder must not suppress a low-space alert for the entire volume.
        observed, errors = [], [str(exc)]
    # A shared worktree can belong to several receipts; count the path only once.
    items = {}
    for row in observed:
        item = {key: row[key] for key in ("experiment", "path", "kind", "status", "reason", "bytes_allocated")}
        item["size_complete"] = row.get("size_complete", True)
        items.setdefault(item["path"], item)
    if registered_paths is not None:
        registered_paths.update(items)
    known = _allocated(items.values())
    rows = sorted(items.values(), key=lambda row: (-row["bytes_allocated"], row["path"]))
    return {"partial": bool(errors) or any(not item["size_complete"] for item in rows),
            "checked_at": datetime.now(timezone.utc).isoformat(), "free_bytes": usage.free,
            "total_bytes": usage.total, "known_bytes": known, "item_count": len(rows),
            "items": rows[:MAX_ROWS], "items_omitted": max(0, len(rows) - MAX_ROWS),
            "errors": errors[:MAX_ROWS], "errors_omitted": max(0, len(errors) - MAX_ROWS)}


def _disk_report(settings, registered_paths):
    from . import sanitizer_discovery

    hardlinks = {}
    try:
        found = sanitizer_discovery.discover(registered_paths=registered_paths, hardlinks=hardlinks)
    except OSError as exc:
        found = {"items": [], "roots": [], "errors": [str(exc)], "partial": True}
    items = found["items"]
    # A clean checkout can still be the source currently running the user's Richi.
    source = getattr(settings, "development_source", None) if getattr(settings, "dev", False) else None
    protected = [Path(p).resolve() for p in (source, getattr(settings, "data_dir", None)) if p]
    cwd = Path.cwd().resolve()
    for item in items:
        path = Path(item["path"])
        if (path == cwd or path in cwd.parents or
                any(path == p or path in p.parents or p in path.parents for p in protected)):
            item.update(recommendation="keep", reason="Путь используется текущим процессом или установкой Richi.")
        elif not item["size_complete"] and item["recommendation"] == "candidate":
            item.update(recommendation="review", reason="Размер измерен частично. Перед очисткой проверьте содержимое.")
    items.sort(key=lambda row: -row["bytes_allocated"])
    errors = found["errors"]
    total = sum(row["counted_bytes"] for row in items)
    candidates = _allocated((row for row in items if row["recommendation"] == "candidate"), hardlinks)
    report = {**found, "checked_at": datetime.now(timezone.utc).isoformat(),
              "bytes_allocated": total, "item_count": len(items),
              "candidate_bytes": min(candidates, total),
              "items": items[:MAX_DISK_ROWS], "items_omitted": max(0, len(items) - MAX_DISK_ROWS),
              "partial": bool(found["partial"] or errors or any(not row["size_complete"] for row in items)),
              "errors": errors[:MAX_ROWS], "errors_omitted": max(0, len(errors) - MAX_ROWS)}
    report["prompt"] = (
        "Посмотри последний ручной отчёт disk_scan в richi sanitizer status для пространства "
        f"{settings.workspace or '(локальная база)'}. Если я выбрал пути, разбери только выбранные. "
        "Проверь, используется ли рабочая копия или кэш сейчас. Для копий проверь изменения, "
        "сохранность результатов и истории в другом репозитории и состояние задачи. Для одинаковых файлов "
        "отдельно проверь, отслеживает ли их Git и кто использует каждый путь. Для кэшей укажи, как они восстанавливаются "
        "и какое приложение нужно закрыть. Покажи, что стоит сохранить и сколько можно освободить. "
        "Запроси моё явное согласие на конкретные пути перед удалением."
    )
    return report


def _prompt(workspace, measured):
    lines = [f"Проверь расход места в пространстве Richi {workspace or '(локальная база)'}. "
             f"На томе свободно {measured['free_bytes'] / GB:.2f} ГБ. "
             f"Найдено объектов экспериментов: {measured['item_count']}, "
             f"на диске они занимают примерно {measured['known_bytes'] / GB:.2f} ГБ.",
             "Начни с richi sanitizer status и свежих отчётов richi cleanup report для указанных экспериментов."]
    if measured.get("partial"):
        lines.append("Часть путей недоступна или учтена частично. Проверь причины неполного измерения.")
    for item in measured["items"][:8]:
        # A filename can contain arbitrary text. Give the agent only generated receipt IDs and sizes.
        lines.append(f"Эксперимент {item['experiment']}, {item['kind']}, {item['bytes_allocated']} байт.")
    lines.append("Проверь, завершены ли задачи, сохранены ли результаты и уникальные коммиты, "
                 "есть ли изменения, другие владельцы или процессы, использующие эти пути. "
                 "Если места мало, запусти ручную проверку выбранного workspace командой richi sanitizer check --discover. "
                 "В отчёте видны общие кэши, временные репозитории и крупные одинаковые файлы. "
                 "Покажи пути, размеры и основания для решения по каждому объекту. "
                 "Запроси моё явное согласие на конкретные пути перед удалением.")
    return "\n".join(lines)


def _alert(state, measured):
    reasons = []
    if state["min_free_bytes"] and measured["free_bytes"] < state["min_free_bytes"]:
        reasons.append("low_disk")
    if state["leftover_bytes"] and measured["known_bytes"] >= state["leftover_bytes"]:
        reasons.append("large_leftovers")
    if not reasons:
        return None
    alert = state["alert"]
    if not alert or alert["reasons"] != reasons:
        alert = {"id": secrets.token_hex(12), "created_at": measured["checked_at"],
                 "reasons": reasons, "delivery": "pending"}
    return dict(alert, prompt=_prompt(state["workspace"], measured))


def check(settings, *, notify=False, discover=False):
    state_file = _path(settings)
    scan_guard = state_file.with_name(state_file.name + ".scan")
    try:
        with private_files.locked(scan_guard, timeout=1):
            registered = set() if discover else None
            measured = _measure(settings, registered)
            disk_scan = _disk_report(settings, registered) if discover else None
            # Users can change thresholds or disable the timer while a large tree is scanned.
            with private_files.locked(state_file):
                return _publish(settings, measured, notify, disk_scan)
    except TimeoutError as exc:
        raise MemoryError("A sanitizer check is already running") from exc


def _publish(settings, measured, notify, disk_scan):
    state = status(settings)
    if disk_scan is not None:
        state["disk_scan"] = disk_scan
    alert = _alert(state, measured)
    state.update(last_check=measured, alert=alert)
    _save(settings, state)
    if notify and state["enabled"] and alert and alert["delivery"] != "submitted":
        try:
            result = sanitizer_schedule.notify(settings, alert)
            alert.update(delivery=result["status"], backend=result["backend"])
            alert.pop("delivery_error", None)
        except MemoryError as exc:
            alert.update(delivery="failed", delivery_error=str(exc))
        _save(settings, state)
    return state
