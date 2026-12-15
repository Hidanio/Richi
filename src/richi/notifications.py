"""Workspace notifications. Only observed source transitions change the private sidecar."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import importlib
import json
import re
import shlex
import sqlite3
import uuid

from richi_launcher.config import ConfigError
from . import artifact_backup, artifact_workspace as workspace
from . import private_files
from .errors import ArtifactError, MemoryError, store_busy


HISTORY_LIMIT = 100
SOURCE_PRIORITY = {"storage": 0, "schema": 1, "punisher": 2, "sanitizer": 3}


def _now():
    return datetime.now(timezone.utc).isoformat()


def store_key(settings):
    try:
        # A registered hard link or alternate spelling denotes the same catalog.
        database = workspace.canonical_database(settings.database)
    except (ArtifactError, OSError, ValueError):
        # The probe will surface the registration error. Keep its diagnostics
        # under the requested path and withhold receipts until identity is known.
        database = settings.database.resolve()
    scope = [settings.workspace, str(database), str(settings.data_dir.resolve())]
    return hashlib.sha256(json.dumps(scope).encode("ascii")).hexdigest()


def workspace_command(settings, *words):
    workspace_name = getattr(settings, "workspace", None)
    if workspace_name not in (None, "default"):
        args = ["richi", "--workspace", workspace_name]
    else:
        args = ["env", "RICHI_DATA_DIR=" + str(settings.data_dir), "richi"]
        config_file = getattr(settings, "config_file", None)
        if workspace_name is None and config_file is not None and config_file.is_file():
            args.extend(["--config", str(config_file)])
        else:
            args.extend(["--workspace", "default"])
        args.extend(["--db", str(settings.database)])
    return shlex.join(args + list(words))


def _storage(required, state, version=None, **extra):
    return dict(state=state, schema_version=version, required_schema=required,
                catalog_available=False, can_publish=False, has_artifacts=None, **extra)


def _identity(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def _probe(settings, api):
    """Match the independent registration before advertising either catalog capability."""
    settings = workspace.canonical_settings(settings)
    _, record = workspace.entry(settings, workspace.registry())
    try:
        inode = _identity(settings.database)
    except FileNotFoundError:
        if record:
            raise ArtifactError("not_found", "Registered workspace database is missing")
        return _storage(api.SCHEMA, "uninitialized"), None
    workspace.check_pending(settings)
    with closing(api.connect(settings.database, readonly=True, timeout=1)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        with api.transaction(conn, write=False):
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            workspace.check_registered_database(settings.database, conn)
            # Recognize Richi even when user_version is newer than our runtime.
            # Prepare cheap probes against the core layout shared since schema 1.
            conn.execute("SELECT id, knowledge_state FROM entries LIMIT 0")
            conn.execute("SELECT id, repo_path FROM projects LIMIT 0")
            if version > api.SCHEMA:
                storage = _storage(api.SCHEMA, "update_required", version,
                                   config_command=workspace_command(settings, "config", "show"))
            else:
                api.backend(conn)
                storage = _storage(api.SCHEMA, "ready" if version == api.SCHEMA else "migration_required", version)
                if version >= 6:
                    registration = workspace.registration(settings, conn)
                    if not api.graph.has_artifact_layout(conn, version):
                        raise ArtifactError("invalid_schema", "The artifact catalog is missing required tables or metadata")
                    published = conn.execute("""SELECT 1 FROM artifact_versions v
                        JOIN artifact_catalog c ON c.entity_id=v.entity_id
                        JOIN entities e ON e.id=c.entity_id WHERE v.closed=1 LIMIT 1""").fetchone()
                    if version >= 7:
                        # Schema 7 already supports publication. Confirm the full layout for the
                        # stored schema before advertising publication or offering migration.
                        artifact_backup.validate_db(conn, registration["uuid"], api, expected_schema=version,
                                                    layout_error="invalid_schema", check_contents=False)
                        if version == 7 and not workspace.has_task_generations(conn):
                            storage["migration_scope"] = "task_corrections"
                    # These are schema capabilities. Publishing checks file permissions,
                    # disk capacity and the supplied artifact at the time of the write.
                    storage.update(catalog_available=True, can_publish=version >= 7,
                                   has_artifacts=published is not None,
                                   list_command=workspace_command(settings, "artifact", "list"))
            if record and record["state"] != "active":
                raise ArtifactError("registration_required", "Workspace registration is pending")
    if _identity(settings.database) != inode:
        raise ArtifactError("busy", "Workspace database changed during inspection")
    return storage, {"inode": inode, "uuid": record["uuid"] if record else None}


def _observe(state, source, signature=None, *, kind=None, title=None, message=None, action=None, details=None):
    """A signature names the condition; a new occurrence gets its own receipt ID."""
    previous = state["active"].get(source)
    if previous and previous["signature"] != signature:
        resolved = state["active"].pop(source)
        resolved["resolved_at"] = _now()
        state["history"].insert(0, resolved)
        if len(state["history"]) > HISTORY_LIMIT:
            state["history"].pop()
            state["history_omitted"] += 1
        previous = None
    if signature is None:
        return
    if previous is None:
        previous = {"id": uuid.uuid4().hex, "source": source, "signature": signature,
                    "created_at": _now(), "resolved_at": None, "read_at": None}
        state["active"][source] = previous
    previous.update(kind=kind, title=title, message=message, action=action, details=details or {})


def _schema(state, storage, settings):
    version, required = storage["schema_version"], storage["required_schema"]
    kind = storage["state"]
    if storage.get("migration_scope") == "task_corrections":
        tail = "Номер схемы останется {}.".format(version) if version == required else "Нужна схема {}.".format(required)
        _observe(state, "schema", "task_corrections:" + str(version), kind="migration_required",
                 title="Обновите базу workspace",
                 message="Просмотр и сохранение файлов доступны. Чтобы исправлять связи файлов с задачами, "
                         "обновите базу workspace. " + tail,
                 action="migration", details=dict(storage, command=workspace_command(settings, "migrate")))
    elif kind == "migration_required":
        message = ("Каталог и сохранение файлов доступны. Для работы со сценариями нужна схема {}."
                   if storage["can_publish"]
                   else "Каталог доступен для просмотра. Для сохранения файлов нужна схема {}."
                   if storage["catalog_available"] else "Чтобы открыть каталог и сохранить первый файл, нужна схема {}.")
        details = dict(storage, command=workspace_command(settings, "migrate"))
        _observe(state, "schema", "migration:" + str(required), kind=kind, title="Обновите базу workspace",
                 message="Текущая схема — {}. ".format(version) + message.format(required),
                 action="migration", details=details)
    elif kind == "update_required":
        dev = bool(getattr(settings, "dev", False))
        development = getattr(settings, "development_source", None) if dev else None
        _observe(state, "schema", "runtime:" + str(version), kind=kind, title="Обновите Richi",
                 message="Схема базы — {}. Эта сборка поддерживает схемы до {}.".format(version, required),
                 action="update", details=dict(storage, dev=dev, development_source=str(development) if development else None))
    elif kind == "ready":
        _observe(state, "schema")


def _punisher(state, report):
    # A worker may finish after another worker or a cached map response may be replayed.
    stamp = report["checked_at"]
    observed = report.get("observed_at", stamp)
    started = datetime.fromisoformat(observed)
    if started.utcoffset() is None or datetime.fromisoformat(stamp).utcoffset() is None:
        raise ValueError("Punisher report timestamps require a timezone")
    last = state["punisher_at"]
    if last and started <= datetime.fromisoformat(last):
        return
    count, signature, complete = report["actionable"], report["signature"], report["coverage"]["complete"]
    if (type(count) is not int or count < 0 or not isinstance(signature, str)
            or not signature or type(complete) is not bool):
        raise ValueError("Invalid Punisher report")
    previous = state["active"].get("punisher")
    fs = report.get("freshness_summary")
    if isinstance(fs, dict):
        structural = fs.get("structural_actionable", 0)
        fresh_total = fs.get("total", 0)
        fresh_notify = bool(fs.get("should_notify"))
        overlap = int(fs.get("unverified_git_drift_overlap", 0))
        should_alert = structural > 0 or fresh_notify
        notif_sig = report.get("notification_signature") or signature
        if not isinstance(notif_sig, str) or not notif_sig:
            raise ValueError("Invalid Punisher notification signature")
        if should_alert and (complete or previous is None or previous["signature"] == notif_sig):
            parts = []
            if fresh_notify:
                if fs.get("git_drift"):
                    parts.append("Git-дрейф: {}".format(fs["git_drift"]))
                aging = fs.get("stale", 0) + fs.get("quarantine_expired", 0)
                if aging:
                    parts.append("истёк TTL / карантин: {}".format(aging))
            eff_structural = max(0, structural - overlap) if fresh_notify else structural
            if eff_structural:
                parts.append("структура: {}".format(eff_structural))
            shown_count = structural + (max(0, fresh_total - overlap) if fresh_notify else 0)
            summary_text = " · ".join(parts) + "." if parts else "Требуют проверки: {}.".format(shown_count)
            details = dict(signature=notif_sig, actionable_count=shown_count,
                           checked_at=stamp, coverage={"complete": complete}, freshness_summary=fs)
            _observe(state, "punisher", notif_sig, kind="punisher_findings",
                     title="Память и свежесть требуют внимания",
                     message=summary_text, action="punisher", details=details)
        elif complete:
            _observe(state, "punisher")
    elif count and (complete or previous is None or previous["signature"] == signature):
        details = dict(signature=signature, actionable_count=count, checked_at=stamp, coverage={"complete": complete})
        _observe(state, "punisher", signature, kind="punisher_findings", title="Punisher нашёл замечания",
                 message="Требуют проверки: {}.".format(count), action="punisher", details=details)
    elif complete:
        _observe(state, "punisher")
    state.update(punisher_at=observed, punisher_complete=complete)


def _sanitizer(state, settings):
    try:
        provider = importlib.import_module(".sanitizer", __package__)
    except ModuleNotFoundError as exc:
        if exc.name != __package__ + ".sanitizer":
            raise
        return "absent"
    result = provider.status(settings)
    measured = result["last_check"]
    if measured is None:
        return "unknown"
    alert = result["alert"]
    if not isinstance(measured, dict) or type(measured["partial"]) is not bool:
        raise ValueError("Invalid sanitizer measurement")
    if datetime.fromisoformat(measured["checked_at"]).utcoffset() is None:
        raise ValueError("Sanitizer checked_at requires a timezone")
    if any(type(measured[key]) is not int or measured[key] < 0 for key in ("free_bytes", "known_bytes")):
        raise ValueError("Invalid sanitizer measurement sizes")
    if alert is not None:
        reasons = alert["reasons"]
        if not isinstance(alert["id"], str) or not alert["id"] or not isinstance(reasons, list):
            raise ValueError("Invalid sanitizer alert")
        messages = []
        if "low_disk" in reasons:
            messages.append("На диске мало свободного места.")
        if "large_leftovers" in reasons:
            messages.append("Временные файлы превысили заданный порог.")
        growth = result.get("growth", {}).get("items", []) if "rapid_growth" in reasons else []
        if growth:
            first = growth[0]
            amount = first["delta_bytes"]
            if type(amount) is not int or amount <= 0:
                raise ValueError("Invalid directory growth size")
            units = ((10**9, "ГБ"), (10**6, "МБ"), (1000, "КБ"), (1, "Б"))
            scale, unit = next((scale, unit) for scale, unit in units if amount >= scale)
            duration = (f'{first["elapsed_seconds"]} с' if first["elapsed_seconds"] < 60
                        else f'{round(first["elapsed_seconds"]/60)} мин')
            messages.append(f'{first["path"]} · +{amount/scale:.2f} {unit} за {duration}.')
        details = dict(alert_id=alert["id"], reasons=reasons, checked_at=measured["checked_at"],
                       command=workspace_command(settings, "sanitizer", "status"))
        for key in ("free_bytes", "known_bytes"):
            details[key] = measured[key]
        for key in ("min_free_bytes", "leftover_bytes"):
            details[key] = result[key]
        confirmed = alert.get("confirmed_leftover_bytes")
        if measured.get("partial") and type(confirmed) is int and confirmed > measured["known_bytes"]:
            details["confirmed_leftover_bytes"] = confirmed
        if growth:
            details["growth"] = growth
        _observe(state, "sanitizer", alert["id"], kind="directory_growth" if growth else "disk_alert",
                 title="Быстро растёт каталог" if growth else "Санитайзер просит проверить диск",
                 message=" ".join(messages) or "Откройте последний отчёт.", action="sanitizer", details=details)
    elif not measured["partial"]:
        _observe(state, "sanitizer")
    return "partial" if measured["partial"] else "ok"


def _fresh(key):
    return dict(version=1, store_key=key, identity=None, active={}, history=[], history_omitted=0,
                punisher_at=None, punisher_complete=None)


def _load(path, key):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _fresh(key)
    except (ValueError, UnicodeError) as exc:
        raise ArtifactError("invalid_state", "Cannot read notification history") from exc
    if (not isinstance(state, dict) or state.get("version") != 1 or state.get("store_key") != key
            or not isinstance(state.get("active"), dict) or not isinstance(state.get("history"), list)
            or not {"identity", "punisher_at", "punisher_complete"} <= state.keys()):
        raise ArtifactError("invalid_state", "Unknown or invalid notification history")
    try:
        # Keep malformed files intact. Even one malformed active item would
        # otherwise turn a poll into a destructive rewrite or an HTTP 500.
        identity = state["identity"]
        if identity is not None:
            if (not isinstance(identity["inode"], list) or len(identity["inode"]) != 2
                    or any(type(n) is not int for n in identity["inode"])
                    or identity["uuid"] is not None and not isinstance(identity["uuid"], str)):
                raise ValueError
        if type(state["history_omitted"]) is not int or state["history_omitted"] < 0:
            raise ValueError
        if state["punisher_at"] is not None:
            if datetime.fromisoformat(state["punisher_at"]).utcoffset() is None:
                raise ValueError
        ids = set()
        for source, card in list(state["active"].items()) + [(None, item) for item in state["history"]]:
            if (card["source"] not in SOURCE_PRIORITY or source is not None and source != card["source"]
                    or (source is None) != (card["resolved_at"] is not None)
                    or not isinstance(card["details"], dict)
                    or not all(isinstance(card[name], str) for name in (
                        "id", "kind", "signature", "title", "message", "action", "created_at"))
                    or card["read_at"] is not None and not isinstance(card["read_at"], str)
                    or card["id"] in ids):
                raise ValueError
            ids.add(card["id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ArtifactError("invalid_state", "Invalid notification occurrence data") from exc
    return state


def _replaced(previous, current):
    if previous["uuid"] and current["uuid"]:
        return previous["uuid"] != current["uuid"]
    return previous["inode"] != current["inode"]


def _acknowledge(active, history, ids, all_active):
    if all_active:
        selected = active
    else:
        selected = [item for item in active + history if item["id"] in ids]
        if len(selected) != len(set(ids)):
            raise ArtifactError("not_found", "Notification occurrence not found")
    stamp = _now()
    for item in selected:
        if item["read_at"] is None:
            item["read_at"] = stamp


def _snapshot(settings, state, api, report, ids, all_active):
    key = state["store_key"]
    errors = {}
    try:
        storage, identity = _probe(settings, api)
    except (OSError, sqlite3.Error, MemoryError, ConfigError, ValueError, KeyError) as exc:
        code = getattr(exc, "code", None) or ("busy" if store_busy(exc) else "io_error")
        errors["storage"] = str(exc)
        storage, identity = _storage(api.SCHEMA, "unavailable", code=code, error=str(exc)), None

    if storage["state"] == "uninitialized" and state["identity"]:
        errors["storage"] = "Previously observed workspace database is missing"
        storage = _storage(api.SCHEMA, "unavailable", code="not_found", error=errors["storage"])
    if identity and state["identity"] and _replaced(state["identity"], identity):
        state.update(_fresh(key))
    if identity:
        state["identity"] = identity
    writable = identity is not None
    if storage["state"] == "unavailable":
        _observe(state, "storage", "unavailable", kind="storage_error", title="Не удалось проверить базу workspace",
                 message=storage["error"], action="retry", details=storage.copy())
    elif identity:
        _observe(state, "storage")
    _schema(state, storage, settings)
    status = dict(storage=storage["state"], schema="ok" if writable else "unknown",
                  sanitizer="unknown", punisher="unknown")
    if writable and storage["state"] != "update_required":
        if report is not None:
            try:
                _punisher(state, report)
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                errors["punisher"] = str(exc)
        if state["punisher_at"]:
            status["punisher"] = "ok" if state["punisher_complete"] else "partial"
        try:
            status["sanitizer"] = _sanitizer(state, settings)
        except (MemoryError, OSError, ValueError, TypeError, KeyError, ImportError) as exc:
            errors["sanitizer"] = str(exc)
    # A missing/different database cannot expose the previous store's reports.
    active = list(state["active"].values())
    history = state["history"]
    if not writable:
        active = [item for item in active if item["source"] == "storage" and errors]
        history = []
    elif status["sanitizer"] == "absent":
        active = [item for item in active if item["source"] != "sanitizer"]
    for source in errors:
        status[source] = "error"
    if ids is not None or all_active:
        if not writable:
            raise ArtifactError(storage.get("code", "not_found"),
                                "Cannot mark notifications as read until the selected workspace database is verified",
                                receipts_available=False)
        _acknowledge(active, history, ids, all_active)
    return dict(workspace=settings.workspace, store_key=key, storage=storage, receipts_available=writable,
                active=sorted(active, key=lambda item: SOURCE_PRIORITY[item["source"]]),
                history=history, history_limit=HISTORY_LIMIT,
                history_omitted=state["history_omitted"] if writable else 0,
                unread_count=sum(item["read_at"] is None for item in active),
                source_errors=errors, source_status=status)


def _run(settings, api, report, ids=None, all_active=False, expected_store_key=None):
    key = store_key(settings)
    if expected_store_key is not None and expected_store_key != key:
        raise ArtifactError("store_changed", "The selected notification workspace has changed")
    path = settings.data_dir / "notifications" / (key + ".json")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with private_files.locked(path, timeout=3):
            state = _load(path, key)
            before = json.dumps(state, sort_keys=True)
            result = _snapshot(settings, state, api, report, ids, all_active)
            after = json.dumps(state, sort_keys=True)
            if before != after:
                private_files.replace(path, after)
            return result
    except TimeoutError as exc:
        raise ArtifactError("busy", "Another process is updating notification history") from exc
    except OSError as exc:
        raise ArtifactError("io_error", "Cannot access notification history: " + str(exc)) from exc


def list_notifications(settings, *, api, punisher_report=None):
    return _run(settings, api, punisher_report)


def record_sanitizer(settings):
    """Observe the saved check before the next scan can resolve a short-lived alert."""
    if settings is None or getattr(settings, "data_dir", None) is None:
        return None
    from . import memory
    try:
        snapshot = list_notifications(settings, api=memory)
        return snapshot["source_errors"].get("sanitizer") or snapshot["source_errors"].get("storage")
    except (MemoryError, OSError, sqlite3.Error) as exc:
        return str(exc)


def record_punisher(settings, report, *, api):
    """Record the summary of a completed, workspace-wide check from the map or CLI."""
    return list_notifications(settings, api=api, punisher_report=report)


def map_notification_snapshot(settings, *, api, store, read_token, punisher_report, db_matches, mark_body=(False, None)):
    changing, body = mark_body
    if changing and (
        not isinstance(body, dict) or set(body) != {"store_key", "ids"}
        or not isinstance(body["store_key"], str) or not re.fullmatch(r"[a-f0-9]{64}", body["store_key"])
        or not isinstance(body["ids"], list) or not 1 <= len(body["ids"]) <= 100
        or not all(isinstance(item, str) and re.fullmatch(r"[a-f0-9]{32}", item) for item in body["ids"])
        or len(set(body["ids"])) != len(body["ids"])
    ):
        return 400, {"error": "Нужны ключ рабочего пространства и список уведомлений", "code": "invalid_request"}
    try:
        if not db_matches():
            return 409, {"error": "База рабочего пространства изменилась. Откройте карту снова", "code": "store_changed"}
        if not changing:
            snapshot = list_notifications(settings, api=api, punisher_report=punisher_report)
        else:
            snapshot = mark_read(settings, notification_ids=body["ids"], expected_store_key=body["store_key"],
                                 api=api, punisher_report=punisher_report)
    except MemoryError as exc:
        status = {"store_changed": 409, "workspace_mismatch": 409, "not_found": 404, "invalid_request": 400}.get(exc.code, 503)
        return status, {"error": str(exc), "code": exc.code}
    except (OSError, sqlite3.Error):
        return 503, {"error": "Уведомления временно недоступны", "code": "unavailable"}
    for card in snapshot["active"]:
        if card["action"] == "migration":
            # Explicit database selection must preserve the artifact directory as well.
            command = ["richi", *store]
            if "--db" in store:
                command = ["env", "RICHI_DATA_DIR=" + str(settings.data_dir), *command]
            card["details"]["commands"] = [shlex.join([*command, "migrate"])]
        elif card["action"] == "update" and getattr(settings, "dev", False) and getattr(settings, "development_source", None):
            card["details"]["development_source"] = str(settings.development_source)
    return 200, dict(snapshot, read_token=read_token)


def map_record_notification_report(settings, report, *, api, db_matches):
    if settings is None or getattr(settings, "data_dir", None) is None:
        return None
    try:
        if not db_matches():
            return "База рабочего пространства изменилась"
        snapshot = record_punisher(settings, report, api=api)
        if snapshot["source_status"]["punisher"] != "unknown" and "punisher" not in snapshot["source_errors"]:
            return None
    except (MemoryError, OSError, sqlite3.Error):
        pass
    # The report remains usable. A later panel refresh retries with the cached report.
    return "Не удалось сохранить уведомление о проверке"


def mark_read(settings, notification_id=None, *, api, all_active=False, notification_ids=None,
              expected_store_key=None, punisher_report=None):
    if sum((notification_id is not None, notification_ids is not None, all_active)) != 1:
        raise ArtifactError("invalid_request", "Select one notification, a list of IDs, or all active notifications")
    ids = [notification_id] if notification_id is not None else notification_ids
    if ids is not None and (not isinstance(ids, (list, tuple)) or not 1 <= len(ids) <= 100
                            or any(not isinstance(value, str) or not value for value in ids)):
        raise ArtifactError("invalid_request", "Expected one to 100 notification IDs")
    return _run(settings, api, punisher_report, ids, all_active, expected_store_key)
