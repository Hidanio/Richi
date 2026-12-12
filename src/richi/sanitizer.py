"""Workspace-local disk checks, saved threshold alerts and opt-in native notifications."""
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import shutil
import threading
import time

from . import cleanup, private_files, sanitizer_growth, sanitizer_schedule
from .errors import MemoryError


GB = 1_000_000_000
MAX_ROWS = 100
MAX_DISK_ROWS = 1000


class ScanProgress:
    """One map's in-flight scan, readable without acquiring the workspace lock."""

    def __init__(self):
        self._lock = threading.Lock()
        self._job = {"state": "idle"}

    def start(self, scope):
        with self._lock:
            self._job = {"state": "running", "run_id": secrets.token_hex(8), "started_at": time.time(),
                         "scope": scope, "phase": "experiments", "directories": 0, "found": 0}

    def update(self, phase, *, done=None, total=None, **counts):
        with self._lock:
            self._job.update(phase=phase, done=done, total=total, **counts)

    def finish(self, partial):
        with self._lock:
            if partial is None:
                self._job["state"] = "failed"
            else:
                self._job.update(state="complete", partial=partial)

    def snapshot(self):
        with self._lock:
            return dict(self._job)


def _path(settings):
    return settings.database.with_name(settings.database.name + ".sanitizer.json")


def _state(settings):
    """Return the last saved check without starting a scan or contacting the GUI."""
    try:
        state = json.loads(_path(settings).read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {"enabled": False, "min_free_bytes": 20 * GB, "leftover_bytes": 5 * GB,
                 "last_check": None, "alert": None}
    except (OSError, ValueError) as exc:
        raise MemoryError("Cannot read sanitizer settings: " + str(exc)) from exc
    if not isinstance(state, dict):
        raise MemoryError("Cannot read sanitizer settings: expected a JSON object")
    state.setdefault("interval_hours", sanitizer_schedule.DEFAULT_INTERVAL_HOURS)
    if not sanitizer_schedule.valid_interval_hours(state["interval_hours"]):
        raise MemoryError("Cannot read sanitizer settings: invalid interval_hours")
    recovery = state.get("worktree_recovery", [])
    if not isinstance(recovery, list) or not all(
        isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("restore_hint"), str)
        for item in recovery
    ):
        raise MemoryError("Cannot read sanitizer settings: invalid worktree_recovery")
    # Older reports kept the Git unlock instructions only in the most recent scan.
    instructions = {(item["path"], item["restore_hint"]) for item in recovery}
    for field in ("growth_history", "growth"):
        if field in state and not isinstance(state[field], dict):
            raise MemoryError("Cannot read sanitizer settings: expected an object in " + field)
    scan = state.get("disk_scan")
    if scan is not None:
        if not isinstance(scan, dict) or not isinstance(scan.get("items"), list):
            raise MemoryError("Cannot read sanitizer settings: invalid disk_scan")
        for row in scan["items"]:
            if not isinstance(row, dict) or not isinstance(row.get("path"), str):
                raise MemoryError("Cannot read sanitizer settings: invalid disk_scan item")
        for field in ("removed_paths", "trashed_paths"):
            paths = scan.get(field, [])
            if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
                raise MemoryError("Cannot read sanitizer settings: invalid " + field)
        pending = scan.get("pending_removals", {})
        if not isinstance(pending, dict) or any(action not in ("delete", "trash") for action in pending.values()):
            raise MemoryError("Cannot read sanitizer settings: invalid pending_removals")
        hints = scan.get("trash_restore_hints", {})
        if not isinstance(hints, dict) or not all(isinstance(hint, str) for hint in hints.values()):
            raise MemoryError("Cannot read sanitizer settings: invalid trash_restore_hints")
        instructions.update(hints.items())
    state["worktree_recovery"] = [dict(path=path, restore_hint=hint) for path, hint in sorted(instructions)]
    previous_store = state.get("growth_history", {}).get("store")
    if previous_store is not None:
        info = settings.database.stat()
        if previous_store != [info.st_dev, info.st_ino]:
            for field in ("growth_history", "growth", "disk_scan", "last_check", "alert"):
                state.pop(field, None)
            state.update(last_check=None, alert=None)
            state["worktree_recovery"] = []
    state.setdefault("growth_bytes", GB)
    state.setdefault("disk_scan", None)
    return dict(state, workspace=settings.workspace)


def _public(state):
    from . import sanitizer_removal

    result = {key: value for key, value in state.items() if key not in {"growth_history", "schedule_change"}}
    if "schedule_change" in state:
        result["schedule_pending"] = True
    if result.get("disk_scan"):
        caches = sanitizer_removal.profile_caches()
        scan = result["disk_scan"]
        removed = {Path(path) for path in scan.get("removed_paths", [])}
        trashed = {Path(path) for path in scan.get("trashed_paths", [])}
        pending = [Path(p) for p in scan.get("pending_removals", {})]
        items = []
        for row in scan.get("items", []):
            path = Path(row["path"])
            if any(path.is_relative_to(prior) or prior.is_relative_to(path) for prior in pending):
                items.append(dict(row, action_unconfirmed=True, can_delete=False, can_trash=False))
            elif path in removed or not removed.isdisjoint(path.parents):
                items.append(dict(row, removed=True, can_delete=False))
            elif path in trashed or not trashed.isdisjoint(path.parents):
                item = dict(row, trashed=True, can_trash=False, can_delete=False)
                hint = scan.get("trash_restore_hints", {}).get(str(path))
                if hint:
                    item["restore_hint"] = hint
                items.append(item)
            elif sanitizer_removal.trashable(row):
                items.append(dict(row, can_trash=True, can_delete=False))
            elif sanitizer_removal.eligible(row, caches):
                items.append(dict(row, can_delete=True))
            else:
                items.append(row)
        result["disk_scan"] = dict(scan, items=items)
    return result


def status(settings):
    return _public(_state(settings))


def _save(settings, state):
    private_files.replace(_path(settings), json.dumps(state, sort_keys=True))


def configuration_error(updates):
    if "enabled" in updates and type(updates["enabled"]) is not bool:
        return "Expected a boolean for enabled"
    if "interval_hours" in updates and not sanitizer_schedule.valid_interval_hours(updates["interval_hours"]):
        return f"Sanitizer interval must be a whole number of hours from 1 to {sanitizer_schedule.MAX_INTERVAL_HOURS}"
    if "retry_schedule" in updates and updates["retry_schedule"] is not True:
        return "Expected true for retry_schedule"
    for key in updates.keys() - {"enabled", "interval_hours", "retry_schedule"}:
        if type(updates[key]) is not int or updates[key] < 0:
            return "Sanitizer thresholds must be nonnegative integer byte counts"
    return None


def _schedule(settings, previous, current, rollback, *, saved=None):
    # Persist only the intervals whose files may be present after interruption.
    # The final atomic settings write commits the new values and clears this intent.
    def remember(intervals, before=None):
        if before is not None:
            # Keep the observed job state in memory until the settings are saved.
            rollback.update(before)
        _save(settings, dict(saved, schedule_change=intervals) if intervals else saved)

    return sanitizer_schedule.set_enabled(
        settings, current is not None, interval_hours=current or previous,
        previous_interval_hours=previous, pending=saved.get("schedule_change") if saved else None,
        remember=remember if saved else None, restore=rollback or None)


def configure(settings, *, enabled=None, interval_hours=None, min_free_bytes=None, leftover_bytes=None,
              growth_bytes=None, retry_schedule=False):
    options = dict(enabled=enabled, interval_hours=interval_hours, min_free_bytes=min_free_bytes,
                   leftover_bytes=leftover_bytes, growth_bytes=growth_bytes)
    updates = {k: v for k, v in options.items() if v is not None}
    error = configuration_error(updates)
    if error:
        raise MemoryError(error)
    with private_files.locked(_path(settings)):
        saved = _state(settings)
        previous = saved["interval_hours"] if saved["enabled"] else None
        state = dict(saved, **updates)
        current = state["interval_hours"] if state["enabled"] else None
        retry = "schedule_change" in saved and (retry_schedule or enabled is not None or interval_hours is not None)
        rollback = {}
        if current != previous or enabled is True or retry:
            state["schedule"] = _schedule(settings, previous, current, rollback, saved=saved)
            state.pop("schedule_change", None)
        try:
            _save(settings, state)
        except OSError:
            # Reapplying the saved interval can still start a stopped job.
            running = rollback.get("active") and rollback.get("enabled")
            if current != previous or (current is not None and rollback and not running):
                _schedule(settings, current, previous, rollback)
                if previous is None or running:
                    try:
                        _save(settings, saved)
                    except OSError:
                        # Keep the original write error and allow a later retry.
                        pass
            raise
        return _public(state)


def removal(settings, path, checked_at, fingerprint=None, *, trash=False):
    """Keep the saved scan from reusing a confirmation after a crash or a failed write."""
    from . import sanitizer_removal

    state_file = _path(settings)
    with private_files.locked(state_file.with_name(state_file.name + ".scan"), timeout=1), private_files.locked(state_file):
        state = _state(settings)
        scan = state.get("disk_scan") or {}
        target = Path(path)
        pending = scan.get("pending_removals", {})
        if any(target.is_relative_to(prior) or Path(prior).is_relative_to(target) for prior in pending):
            raise MemoryError("Исход предыдущего действия не подтверждён в отчёте. Запустите новую проверку.")
        reserved = False

        def reserve_path(restore_hint=None):
            nonlocal reserved
            scan.setdefault("pending_removals", {})[path] = "trash" if trash else "delete"
            if restore_hint:
                # The process can stop after locking Git or moving the directory but before recording success.
                state["worktree_recovery"].append(dict(path=path, restore_hint=restore_hint))
            _save(settings, state)
            reserved = True

        try:
            result = sanitizer_removal.process(settings, scan, path, checked_at, fingerprint,
                                               trash=trash, before_change=reserve_path)
        except (MemoryError, OSError, RuntimeError, ValueError) as exc:
            if not reserved:
                raise
            raise MemoryError(str(exc) + " Для повторного действия запустите новую проверку диска.") from exc
        if not trash and fingerprint is None:
            return result
        del scan["pending_removals"][path]
        if not scan["pending_removals"]:
            del scan["pending_removals"]
        scan.setdefault("trashed_paths" if trash else "removed_paths", []).append(path)
        feedback = {}
        if trash and result:
            scan.setdefault("trash_restore_hints", {})[path] = result
            feedback["restore_hint"] = result
        try:
            _save(settings, state)
        except OSError as exc:
            feedback["removal_warning"] = (
                "Действие выполнено, но сохранить результат в отчёте не удалось. "
                "Запустите новую проверку диска. " + str(exc))
        return dict(_public(state), **feedback)


def _allocated(items, hardlinks=None, *, reclaimable=True):
    """Count physical blocks once. Reclaimable blocks also require every link to be selected."""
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
    total += sum(blocks for blocks, nlink, entries in linked_files.values() if not reclaimable or entries == nlink)
    return total


def _measure(settings, registered_paths=None, growth_rows=None, progress=None):
    usage = shutil.disk_usage(settings.database.parent)
    hardlinks = {}
    try:
        observed, errors = cleanup.workspace_inventory(settings, growth_roots=growth_rows, progress=progress,
                                                       hardlinks=hardlinks)
    except (MemoryError, OSError, ValueError) as exc:
        # A denied folder must not suppress a low-space alert for the entire volume.
        observed, errors = [], [str(exc)]
    # A shared worktree can belong to several receipts; count the path only once.
    items = {}
    for row in observed:
        item = {key: row[key] for key in ("experiment", "path", "kind", "status", "reason", "bytes_allocated")}
        item["size_complete"] = row.get("size_complete", True)
        items.setdefault(item["path"], item)
    if growth_rows is not None:
        growth_rows.extend(row for row in observed if row.get("directory_id"))
    if registered_paths is not None:
        registered_paths.update(items)
    known = _allocated(items.values(), hardlinks, reclaimable=False)
    rows = sorted(items.values(), key=lambda row: (-row["bytes_allocated"], row["path"]))
    return {"partial": bool(errors) or any(not item["size_complete"] for item in rows),
            "checked_at": datetime.now(timezone.utc).isoformat(), "free_bytes": usage.free,
            "total_bytes": usage.total, "known_bytes": known, "item_count": len(rows),
            "items": rows[:MAX_ROWS], "items_omitted": max(0, len(rows) - MAX_ROWS),
            "errors": errors[:MAX_ROWS], "errors_omitted": max(0, len(errors) - MAX_ROWS)}


def _disk_report(settings, registered_paths, *, agent_only=False, progress=None):
    from . import sanitizer_discovery

    hardlinks = {}
    try:
        found = sanitizer_discovery.discover(registered_paths=registered_paths, hardlinks=hardlinks,
                                            agent_only=agent_only, progress=progress)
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
    report = {**found, "scope": "agents" if agent_only else "local", "checked_at": datetime.now(timezone.utc).isoformat(),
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
                 "Если места мало, открой Санитайзер этого workspace и нажми «Проверить сейчас». "
                 "В отчёте видны общие кэши, временные репозитории и крупные одинаковые файлы. "
                 "Покажи пути, размеры и основания для решения по каждому объекту. "
                 "Запроси моё явное согласие на конкретные пути перед удалением.")
    return "\n".join(lines)


def _alert(state, measured):
    alert = state["alert"]
    reasons = []
    if state["min_free_bytes"] and measured["free_bytes"] < state["min_free_bytes"]:
        reasons.append("low_disk")
    known_bytes = measured["known_bytes"]
    if (measured["partial"] and known_bytes < state["leftover_bytes"]
            and alert and "large_leftovers" in alert["reasons"]):
        # An incomplete inventory gives a lower bound. Keep the last observation
        # that supports this episode until a complete check resolves it.
        prior = alert.get("confirmed_leftover_bytes", (state["last_check"] or {}).get("known_bytes", 0))
        known_bytes = max(known_bytes, prior)
    if state["leftover_bytes"] and known_bytes >= state["leftover_bytes"]:
        reasons.append("large_leftovers")
    growth = state.get("growth", {}).get("items", [])
    if growth:
        reasons.append("rapid_growth")
    if not reasons:
        return None
    growth_paths = {row["path"] for row in growth}
    if not alert or alert["reasons"] != reasons or growth_paths.difference(alert.get("growth_paths", [])):
        alert = {"id": secrets.token_hex(12), "created_at": measured["checked_at"],
                 "reasons": reasons, "delivery": "pending"}
    if growth:
        alert["growth_paths"] = sorted(growth_paths)
    if "large_leftovers" in reasons:
        alert["confirmed_leftover_bytes"] = known_bytes
    prompt = _prompt(state["workspace"], measured)
    if growth:
        prompt += "\nПроверь измерения каталогов в поле growth команды richi sanitizer status."
    return dict(alert, prompt=prompt)


def check(settings, *, notify=False, discover=False, record=None, agent_only=False, progress=None):
    state_file = _path(settings)
    scan_guard = state_file.with_name(state_file.name + ".scan")
    try:
        with private_files.locked(scan_guard, timeout=1):
            registered = set() if discover else None
            growth_rows = []
            measured = _measure(settings, registered, growth_rows, progress=progress)
            disk_scan = None
            if discover:
                disk_scan = _disk_report(settings, registered, agent_only=agent_only, progress=progress)
                if progress:
                    progress("saving")
            # Users can change thresholds or disable the timer while a large tree is scanned.
            with private_files.locked(state_file):
                result = _publish(settings, measured, notify, disk_scan, growth_rows)
            if record is not None:
                error = record(settings)
                if error:
                    result["notification_error"] = error
            return result
    except TimeoutError as exc:
        raise MemoryError("A sanitizer check is already running") from exc


def _publish(settings, measured, notify, disk_scan, growth_rows):
    state = _state(settings)
    stat = settings.database.stat()
    store = [stat.st_dev, stat.st_ino]
    history = state.get("growth_history", {})
    if history.get("store") != store:
        history = {"store": store}
    # Registered paths have their own measurement method. Once adopted, a path
    # must not inherit a stale manual-discovery alert during background checks.
    discovered = history.get("discovered", {})
    for row in growth_rows:
        if row.get("directory_id"):
            discovered.pop(row["path"], None)
    findings = []
    compared = 0
    stamp = measured["checked_at"]
    window = sanitizer_growth.window_seconds(state["interval_hours"])
    scans = [("registered", growth_rows, stamp, measured["partial"], None)]
    if disk_scan is not None:
        scans.append(("discovered", disk_scan["items"], disk_scan.get("checked_at", stamp),
                      disk_scan.get("partial", False) or bool(disk_scan.get("items_omitted")),
                      disk_scan.get("scope", "local")))
    else:
        scans.append(("discovered", [], stamp, True, None))
    for name, rows, checked_at, partial, scope in scans:
        history[name], found, count = sanitizer_growth.observe(
            history.get(name, {}), rows, checked_at, state["growth_bytes"], partial=partial, scope=scope,
            window=window, notify=notify)
        findings.append(found)
        compared += count
    partial = (measured["partial"] or len(growth_rows) > sanitizer_growth.MAX_PATHS or
               bool(disk_scan and (disk_scan.get("partial") or disk_scan.get("items_omitted"))))
    state.update(growth_history=history, growth=dict(sanitizer_growth.summarize(findings, window=window),
                                                     compared=compared, partial=partial))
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
    return _public(state)
