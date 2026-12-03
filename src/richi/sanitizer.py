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


def _measure(settings):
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
    counted, known = set(), 0
    for name in sorted(items, key=lambda p: len(Path(p).parts)):
        path = Path(name)
        if items[name]["bytes_allocated"] and not any(p in counted for p in path.parents):
            known += items[name]["bytes_allocated"]
            counted.add(path)
    rows = sorted(items.values(), key=lambda row: (-row["bytes_allocated"], row["path"]))
    return {"partial": bool(errors) or any(not item["size_complete"] for item in rows),
            "checked_at": datetime.now(timezone.utc).isoformat(), "free_bytes": usage.free,
            "total_bytes": usage.total, "known_bytes": known, "item_count": len(rows),
            "items": rows[:MAX_ROWS], "items_omitted": max(0, len(rows) - MAX_ROWS),
            "errors": errors[:MAX_ROWS], "errors_omitted": max(0, len(errors) - MAX_ROWS)}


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
                 "Если свободного места мало, а известных остатков мало, уточни источник отдельным замером. "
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


def check(settings, *, notify=False):
    state_file = _path(settings)
    scan_guard = state_file.with_name(state_file.name + ".scan")
    try:
        with private_files.locked(scan_guard, timeout=1):
            measured = _measure(settings)
            # Users can change thresholds or disable the timer while a large tree is scanned.
            with private_files.locked(state_file):
                return _publish(settings, measured, notify)
    except TimeoutError as exc:
        raise MemoryError("A sanitizer check is already running") from exc


def _publish(settings, measured, notify):
    state = status(settings)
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
