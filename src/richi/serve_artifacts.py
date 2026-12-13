"""HTTP endpoints for the workspace artifact catalog, viewer and storage control panel."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import socket
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, quote
import zipfile

from richi_launcher.config import ConfigError
from . import (
    artifact_commands,
    artifact_objects,
    artifact_shortlinks,
    artifact_workspace,
    storage,
)
from .errors import ArtifactCodecUnavailable, ArtifactError, MemoryError, store_busy


STATIC_ASSETS = {
    "/storage-panel.css": "text/css; charset=utf-8",
    "/storage-panel.js": "text/javascript; charset=utf-8",
}

STORE_HEADER = "X-Richi-Storage-Store"

GET_PATHS = frozenset({
    "/api/storage/overview",
    "/api/storage/tasks",
    "/api/storage/task-membership",
    "/api/storage/citation-membership",
    "/api/storage/tree",
    "/api/artifacts/list",
    "/api/artifacts/suggest",
    "/api/artifacts/show",
    "/api/artifacts/diff",
    "/api/artifacts/content",
    "/api/artifacts/download",
})

MAX_TREE_CARDS = 200
MAX_TREE_FILES = 2500
MAX_FILES_PER_TREE_VERSION = 200
MAX_TREE_LINKS = 2000

CATALOG_MUTATION_PATHS = frozenset({
    "/api/artifacts/tag",
    "/api/artifacts/link",
    "/api/artifacts/unlink",
    "/api/artifacts/reinstate",
    "/api/artifacts/shorten",
})

MAINTENANCE_PATHS = frozenset({
    "/api/storage/verify",
    "/api/storage/repack",
    "/api/storage/optimize",
})

POST_PATHS = CATALOG_MUTATION_PATHS | MAINTENANCE_PATHS

QUERY_LIMIT = 8192
# The longest version address is 220 ASCII characters. Each UTF-8 path byte
# can add a three-character percent escape after the separating slash.
MAX_ARTIFACT_URI = 220 + 1 + 3 * artifact_objects.MAX_PATH_BYTES
# A history cursor holds a revision, a base64url task ID and a SHA-256 digest.
MAX_HISTORY_CURSOR = 19 + 1 + 1067 + 1 + 64
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024

_STATUS_BY_CODE = {
    "not_found": 404,
    "invalid_reference": 400,
    "invalid_path": 400,
    "invalid_cursor": 400,
    "project_mismatch": 400,
    "budget_too_small": 400,
    "invalid_request": 400,
    "limit_exceeded": 413,
    "download_too_large": 413,
    "busy": 503,
    "io_error": 503,
    "unavailable": 503,
    "codec_unavailable": 503,
    "unsupported_filesystem": 503,
}


class StorageLocks:
    """Separate concurrency guards and database inode identity for storage endpoints."""

    def __init__(self, database=None):
        self.catalog_write_lock = threading.Lock()
        self.maintenance_lock = threading.Lock()
        self.overview_deep_lock = threading.Lock()
        self.download_semaphore = threading.BoundedSemaphore(2)
        self._db_path = Path(database).resolve() if database is not None else None
        self._identity_lock = threading.Lock()
        try:
            self._db_identity = self._db_path.stat() if self._db_path is not None else None
        except FileNotFoundError:
            self._db_identity = None

    def initial_stat(self):
        return self._db_identity

    def database_matches(self, database=None):
        target = self._db_path if database is None else Path(database).resolve()
        if target is None:
            return True
        with self._identity_lock:
            try:
                current = target.stat()
            except FileNotFoundError:
                return self._db_identity is None
            if self._db_identity is None:
                self._db_identity = current
                return True
            return os.path.samestat(self._db_identity, current)


def _http_status(code):
    if code in _STATUS_BY_CODE:
        return _STATUS_BY_CODE[code]
    if code:
        return 409
    return 400


def _error_response(exc):
    if store_busy(exc):
        return 503, {"error": "Хранилище занято другой операцией; повторите запрос", "code": "busy"}
    if isinstance(exc, sqlite3.OperationalError) and "interrupted" in str(exc).lower():
        return 503, {"error": "Запрос к базе данных превысил лимит времени; уточните фильтр", "code": "busy"}
    if isinstance(exc, (sqlite3.Error, OSError)) or (
        isinstance(exc, MemoryError)
        and not getattr(exc, "code", None)
        and isinstance(exc.__cause__, (sqlite3.Error, OSError))
    ):
        return 503, {"error": str(exc), "code": "io_error"}
    code = getattr(exc, "code", None) or ("unavailable" if isinstance(exc, ConfigError) else "invalid_request")
    payload = {"error": str(exc), "code": code}
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        for key, value in details.items():
            if key not in payload:
                payload[key] = value
    return _http_status(code), payload


def _has_control_chars(value):
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _parse_query(raw_query, allowed, *, ints=(), bools=()):
    if len(raw_query) > QUERY_LIMIT:
        raise ArtifactError("limit_exceeded", "Query exceeds the size limit")
    if not raw_query:
        return {}
    try:
        parsed = parse_qs(raw_query, keep_blank_values=True, strict_parsing=True, max_num_fields=max(1, len(allowed)))
    except ValueError as exc:
        raise ArtifactError("invalid_request", "Invalid query parameters") from exc
    if parsed.keys() - set(allowed) or any(len(values) != 1 for values in parsed.values()):
        raise ArtifactError("invalid_request", "Unsupported or repeated query parameter")
    result = {}
    for key, values in parsed.items():
        raw = values[0]
        # A tag and its search prefix can contain whitespace accepted by the CLI.
        if "\x00" in raw or (key not in {"tag", "prefix"} and _has_control_chars(raw)):
            raise ArtifactError("invalid_request", f"Invalid characters in {key}")
        if key in ints:
            if not re.fullmatch(r"[0-9]{1,9}", raw):
                raise ArtifactError("invalid_request", f"Parameter {key} must be a non-negative integer")
            result[key] = int(raw)
        elif key in bools:
            if raw not in {"0", "1"}:
                raise ArtifactError("invalid_request", f"Parameter {key} must be 0 or 1")
            result[key] = raw == "1"
        else:
            result[key] = raw
    return result


def _bounded_int(value, minimum, maximum, name):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ArtifactError("invalid_request", f"{name} must be an integer between {minimum} and {maximum}")
    return value


def _optional_str(value, name, *, max_len=2048, allow_empty=False):
    if value is None:
        return None
    if not isinstance(value, str) or _has_control_chars(value) or len(value) > max_len:
        raise ArtifactError("invalid_request", f"Invalid {name}")
    if not value and not allow_empty:
        return None
    return value


def _required_str(value, name, *, max_len=2048):
    cleaned = _optional_str(value, name, max_len=max_len, allow_empty=False)
    if cleaned is None:
        raise ArtifactError("invalid_request", f"Missing required parameter: {name}")
    return cleaned


def _command_args(action, **overrides):
    defaults = {
        "action": action,
        "project": None,
        "project_path": None,
        "task": None,
        "role": None,
        "type": None,
        "tag": None,
        "general": False,
        "id": None,
        "all_versions": False,
        "count": False,
        "prefix": "",
        "limit": 50,
        "after": None,
        "max_chars": 64000,
        "max_bytes": 65536,
        "uri": None,
        "section": None,
        "before": None,
        "after_version": None,
        "raw": False,
        "add": [],
        "remove": [],
        "expected_updated_at": None,
        "target": None,
        "expected_revision": None,
        "expected_generation": None,
        "reason": None,
        "cancel": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _card_metadata(conn, artifact_id):
    entity_id = "artifact:" + artifact_id
    row = conn.execute(
        """SELECT e.title, e.updated_at, e.tags, c.artifact_type
           FROM artifact_catalog c JOIN entities e ON e.id = c.entity_id
           WHERE c.entity_id = ?""",
        (entity_id,),
    ).fetchone()
    if row is None:
        return None
    projects = [
        r[0]
        for r in conn.execute(
            "SELECT project_id FROM artifact_projects WHERE entity_id = ? ORDER BY project_id",
            (entity_id,),
        )
    ]
    raw_tags = row["tags"]
    try:
        tags = json.loads(raw_tags) if raw_tags else []
    except ValueError:
        tags = []
    return {
        "artifact_id": artifact_id,
        "title": row["title"],
        "updated_at": row["updated_at"],
        "tags": tags if isinstance(tags, list) else [],
        "artifact_type": row["artifact_type"],
        "projects": projects,
    }


def _enrich_task_rows(conn, rows):
    if not rows:
        return
    task_ids = list({row["task_id"] for row in rows if isinstance(row.get("task_id"), str)})
    if not task_ids:
        return
    titles = {}
    for start in range(0, len(task_ids), 400):
        chunk = task_ids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"SELECT id, title FROM entries WHERE id IN ({marks}) AND knowledge_state <> 'superseded'",
            tuple(chunk),
        ):
            titles[r["id"]] = r["title"]
    for row in rows:
        tid = row.get("task_id")
        if tid in titles:
            row["task_title"] = titles[tid]


def _enrich_file_links(conn, rows, store_uuid, key_name):
    if not rows or not store_uuid:
        return
    visible_uris = [
        row.get(key_name)
        for row in rows
        if isinstance(row, dict) and not row.get("external_project") and isinstance(row.get(key_name), str)
    ]
    short_map = artifact_shortlinks.existing_many(conn, visible_uris)
    parsed_targets = []
    version_ids = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("external_project"):
            row["short_uri"] = None
            continue
        uri = row.get(key_name)
        if not isinstance(uri, str):
            continue
        row["short_uri"] = short_map.get(uri)
        try:
            entity_id, version_uid, path = artifact_objects.parse(uri, store_uuid)
        except ArtifactError:
            continue
        parsed_targets.append((row, entity_id, version_uid, path))
        version_ids.add(version_uid)

    if not parsed_targets:
        return
    version_id_list = list(version_ids)
    info_map = {}
    for start in range(0, len(version_id_list), 400):
        chunk = version_id_list[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"""SELECT e.id AS entity_id, v.version_uid, e.title, v.version
                FROM entities e JOIN artifact_versions v ON v.entity_id = e.id
                WHERE v.version_uid IN ({marks})""",
            tuple(chunk),
        ):
            info_map[(r["entity_id"], r["version_uid"])] = (r["title"], r["version"])
    for row, entity_id, version_uid, path in parsed_targets:
        info = info_map.get((entity_id, version_uid))
        if info is not None:
            row["artifact_id"] = entity_id[9:]
            row["card_title"] = info[0]
            row["version"] = info[1]
            row["path"] = path
            row["version_uri"] = artifact_objects.address(store_uuid, entity_id, version_uid, None)


def _version_activity_sql(catalog, project):
    """Whether v has a current task use or a visible consumer in this project."""
    table = "artifact_active_tasks" if catalog.use_corrections else "artifact_tasks"
    task_scope = " AND t.project_id=?" if project else ""
    link_scope = _incoming_project_scope(project)
    expr = f"""EXISTS (SELECT 1 FROM {table} t WHERE t.entity_id=v.entity_id
        AND t.version_uid=v.version_uid AND t.role='used'{task_scope})
        OR EXISTS (SELECT 1 FROM artifact_file_links l JOIN artifact_versions sv
          ON sv.entity_id=l.src_id AND sv.version_uid=l.src_version_uid AND sv.closed=1
          WHERE l.dst_id=v.entity_id AND l.dst_version_uid=v.version_uid{link_scope})"""
    return expr, (project, project) if project else ()


def _incoming_project_scope(project):
    if not project:
        return ""
    return " AND EXISTS (SELECT 1 FROM artifact_projects p WHERE p.entity_id=l.src_id AND p.project_id=?)"


def _enrich_show_in_tx(conn, catalog, payload):
    artifact_id = payload.get("artifact_id")
    if not isinstance(artifact_id, str):
        return payload
    store_uuid = artifact_workspace.metadata(conn, "artifact_store_uuid")
    meta = _card_metadata(conn, artifact_id)
    if meta is not None:
        payload["card"] = meta
    version_uid = payload.get("version_uid")
    if isinstance(version_uid, str):
        vproj = conn.execute(
            "SELECT project_id FROM artifact_versions WHERE entity_id = ? AND version_uid = ?",
            ("artifact:" + artifact_id, version_uid),
        ).fetchone()
        if vproj is not None:
            payload["project_id"] = vproj["project_id"]

    candidate_uris = []
    version_uri = payload.get("version_uri")
    if isinstance(version_uri, str):
        candidate_uris.append(version_uri)
    file_obj = payload.get("file")
    if isinstance(file_obj, dict) and isinstance(file_obj.get("uri"), str):
        candidate_uris.append(file_obj["uri"])
    if isinstance(payload.get("files"), list):
        for fitem in payload["files"]:
            if isinstance(fitem, dict) and isinstance(fitem.get("uri"), str):
                candidate_uris.append(fitem["uri"])
    if isinstance(payload.get("versions"), list):
        for item in payload["versions"]:
            if isinstance(item, dict) and isinstance(item.get("version_uri"), str):
                candidate_uris.append(item["version_uri"])

    short_map = artifact_shortlinks.existing_many(conn, candidate_uris)
    if isinstance(version_uri, str):
        payload["short_uri"] = short_map.get(version_uri)
    if isinstance(file_obj, dict) and isinstance(file_obj.get("uri"), str):
        file_obj["short_uri"] = short_map.get(file_obj["uri"])
    if isinstance(payload.get("files"), list):
        for fitem in payload["files"]:
            if isinstance(fitem, dict) and isinstance(fitem.get("uri"), str):
                fitem["short_uri"] = short_map.get(fitem["uri"])
    if payload.get("versions"):
        versions = payload["versions"]
        expr, params = _version_activity_sql(catalog, catalog.project)
        marks = ",".join("?" for _ in versions)
        activity = dict(conn.execute(
            f"SELECT v.version_uid, {expr} FROM artifact_versions v WHERE v.version_uid IN ({marks})",
            (*params, *(v["version_uid"] for v in versions)),
        ))
        for item in versions:
            item["active_use"] = bool(activity[item["version_uid"]])
            item["short_uri"] = short_map.get(item["version_uri"])
    if isinstance(payload.get("tasks"), list):
        _enrich_task_rows(conn, payload["tasks"])
    if isinstance(payload.get("task-history"), list):
        _enrich_task_rows(conn, payload["task-history"])
    if isinstance(payload.get("outgoing"), list):
        _enrich_file_links(conn, payload["outgoing"], store_uuid, "target_uri")
    if isinstance(payload.get("incoming"), list):
        _enrich_file_links(conn, payload["incoming"], store_uuid, "source_uri")
    return payload


def _enrich_diff_in_tx(conn, catalog, payload):
    # The comparison has already resolved short links and checked both versions' project.
    before = {"target_uri": payload["before_uri"]}
    after = {"target_uri": payload["after_uri"]}
    _enrich_file_links(conn, [before, after, *payload["uses"]], catalog.uid, "target_uri")
    payload.update(artifact_id=before["artifact_id"], card_title=before["card_title"],
                   before_version=before["version"], after_version=after["version"])
    return payload


def _enrich_list_in_tx(conn, _catalog, payload):
    rows = payload.get("rows")
    if isinstance(rows, list) and rows:
        short_map = artifact_shortlinks.existing_many(
            conn,
            (row.get("matched_version_uri") for row in rows if isinstance(row, dict)),
        )
        for row in rows:
            matched = row.get("matched_version_uri")
            if isinstance(matched, str):
                row["short_uri"] = short_map.get(matched)
    return payload


@contextmanager
def _workspace_lock(settings, database):
    target = settings if settings is not None else SimpleNamespace(database=Path(database))
    with artifact_workspace.operation_lock(target, exclusive=False, create=False):
        yield


def _check_database_matches(handler, locks=None, database=None):
    if locks is not None and hasattr(locks, "database_matches"):
        return locks.database_matches(database)
    checker = getattr(handler, "storage_database_matches", None)
    if checker is not None:
        return checker()
    fallback = getattr(handler, "notification_database_matches", None)
    return True if fallback is None else fallback()


def _require_same_database(handler, locks=None, database=None):
    if not _check_database_matches(handler, locks, database):
        raise ArtifactError(
            "database_replaced",
            "Файл базы данных на диске был заменён или восстановлен. Перезапустите richi map для этого пространства.",
        )


def _check_store_header(handler, store_key):
    expected = handler.headers.get(STORE_HEADER)
    if expected is not None and store_key is not None and expected != store_key:
        handler.send_data(
            409,
            {"error": "По этому адресу теперь открыто другое пространство", "code": "store_changed"},
        )
        return False
    return True


def _cli_words(store_args, settings=None):
    prefix = []
    if settings is not None and getattr(settings, "data_dir", None) is not None and "--db" in (store_args or ()):
        prefix = ["env", f"RICHI_DATA_DIR={settings.data_dir}"]
    return [*prefix, "richi", *(store_args or ())]


def _cli_prefix(store_args, settings=None):
    return shlex.join(_cli_words(store_args, settings))


def _agent_workspace_name(settings, database, workspace_name, store_args):
    if settings is None or not workspace_name:
        return None
    try:
        from richi_launcher.config import resolve_settings

        expected_db = resolve_settings(workspace=workspace_name, environ={}).database.resolve()
        if expected_db == Path(database).resolve():
            return workspace_name
        return None
    except Exception:
        return workspace_name if "--db" not in (store_args or ()) else None


def _norm_fold(value):
    return str(value or "").casefold().replace("ё", "е")


def _task_artifact_counts(conn, schema, api, project):
    if schema < 6 or not api.graph.has_artifacts(conn):
        return {}
    active_table = "artifact_active_tasks" if schema >= 7 else "artifact_tasks"
    project_scope = " AND t.project_id=?" if project else ""
    totals = """count(DISTINCT entity_id),
                count(DISTINCT CASE WHEN role='produced' THEN entity_id END),
                count(DISTINCT CASE WHEN role='used' THEN entity_id END)"""
    # A card may be attached to the same task in more than one project.
    # Count distinct cards again at workspace scope for the task picker.
    workspace_counts = "" if project else f" UNION ALL SELECT NULL, task_id, {totals} FROM facts GROUP BY task_id"
    sql = f"""WITH facts AS (
                  SELECT t.project_id, t.task_id, t.entity_id, t.role
                  FROM {active_table} t JOIN artifact_versions v
                  ON v.entity_id=t.entity_id AND v.version_uid=t.version_uid
                  WHERE v.closed=1{project_scope}
              )
              SELECT project_id, task_id, {totals} FROM facts GROUP BY project_id, task_id{workspace_counts}"""
    return {(pid, tid): (all_cards, produced, used)
            for pid, tid, all_cards, produced, used in conn.execute(sql, (project,) if project else ())}


def _query_tasks(conn, schema, api, *, project=None, query="", with_artifacts=False, limit=40, per_project_cap=None):
    if schema < 1:
        return [], {"total": 0, "with_artifacts": 0}, {}
    counts = _task_artifact_counts(conn, schema, api, project)
    sql = """SELECT e.id, e.title, e.jira_key, e.work_state, e.updated_at, ep.project_id
             FROM entries e JOIN entry_projects ep ON ep.entry_id = e.id
             WHERE e.kind = 'task' AND e.knowledge_state <> 'superseded'"""
    params = ()
    if project:
        sql += " AND ep.project_id = ?"
        params = (project,)
    sql += " ORDER BY e.updated_at DESC, e.id, ep.project_id"

    grouped = {}
    ordered_ids = []
    project_totals = {}
    for row in conn.execute(sql, params):
        tid = row["id"]
        pid = row["project_id"]
        project_count = counts.get((pid, tid), (0, 0, 0))[0]
        ptot = project_totals.setdefault(pid, {"total": 0, "with_artifacts": 0})
        ptot["total"] += 1
        if project_count > 0:
            ptot["with_artifacts"] += 1
        existing = grouped.get(tid)
        if existing is None:
            ac, pc, uc = counts.get((project, tid), (0, 0, 0))
            grouped[tid] = {
                "id": tid,
                "title": row["title"],
                "jira_key": row["jira_key"],
                "project_id": pid,
                "projects": [pid],
                "work_state": row["work_state"],
                "updated_at": row["updated_at"],
                "artifact_count": ac,
                "produced_count": pc,
                "used_count": uc,
                "project_artifact_counts": {pid: project_count},
            }
            ordered_ids.append(tid)
        else:
            if pid not in existing["projects"]:
                existing["projects"].append(pid)
            existing["project_artifact_counts"][pid] = project_count

    tokens = [tok for tok in _norm_fold(query).split() if tok]
    matched = []
    total_in_scope = len(ordered_ids)
    total_with_artifacts = 0
    for tid in ordered_ids:
        item = grouped[tid]
        if item["artifact_count"] > 0:
            total_with_artifacts += 1
        if with_artifacts and item["artifact_count"] == 0:
            continue
        if tokens:
            hay = " ".join((
                _norm_fold(item["title"]),
                _norm_fold(item["id"]),
                _norm_fold(item["jira_key"]),
            ))
            if not all(tok in hay for tok in tokens):
                continue
        matched.append(item)
    if not tokens:
        matched.sort(key=lambda item: (item["artifact_count"] == 0,))
    if per_project_cap is not None and not project:
        selected = []
        seen_sel = set()
        proj_taken = {}
        for item in matched:
            pids = item["projects"] or [item["project_id"]]
            if any(proj_taken.get(pid, 0) < per_project_cap for pid in pids):
                for pid in pids:
                    proj_taken[pid] = proj_taken.get(pid, 0) + 1
                if item["id"] not in seen_sel:
                    seen_sel.add(item["id"])
                    selected.append(item)
                    if len(selected) >= limit:
                        break
        return selected, {"total": total_in_scope, "with_artifacts": total_with_artifacts}, project_totals
    return matched[:limit], {"total": total_in_scope, "with_artifacts": total_with_artifacts}, project_totals


def _server_port(handler):
    addr = getattr(getattr(handler, "server", None), "server_address", None)
    if isinstance(addr, tuple) and len(addr) >= 2 and isinstance(addr[1], int) and addr[1] > 0:
        return addr[1]
    return None


def _exclusive_cli_command(cli_words, _port, action_words):
    return shlex.join([*cli_words, *action_words])


def _missing_db_diagnosis(settings, database, cli_words, port=None):
    init_cmd = shlex.join([*cli_words, "init"])
    try:
        records = artifact_workspace.registry()
        rec = None
        if settings is not None and hasattr(settings, "workspace") and getattr(settings, "data_dir", None) is not None:
            try:
                _, rec = artifact_workspace.entry(settings, records)
            except ConfigError:
                rec = None
        if rec is None:
            _, rec = artifact_workspace.database_registration(Path(database), records)
    except ArtifactError as exc:
        return exc.code or "workspace_mismatch", str(exc), None
    except (OSError, ConfigError):
        rec = None
    if isinstance(rec, dict) and rec.get("state") == "active":
        restore_cmd = _exclusive_cli_command(cli_words, port, ["artifact", "restore", "./richi-workspace-bundle"])
        return (
            "restore_required",
            f"Файл базы зарегистрированного хранилища отсутствует. Восстановите его из резервного комплекта: {restore_cmd}",
            restore_cmd,
        )
    return (
        "uninitialized",
        f"База workspace ещё не инициализирована. Выполните {init_cmd}.",
        init_cmd,
    )


def _read_overview(handler, settings, database, workspace_name, store_args, editing, deep, locks, store_key, api):
    cli_words = _cli_words(store_args, settings)
    cli = shlex.join(cli_words)
    port = _server_port(handler)
    init_cmd = shlex.join([*cli_words, "init"])
    migrate_cmd = _exclusive_cli_command(cli_words, port, ["migrate"])
    base = {
        "status": "ok",
        "editing": bool(editing),
        "workspace": workspace_name,
        "agent_workspace": _agent_workspace_name(settings, database, workspace_name, store_args),
        "map_port": port,
        "store_key": store_key,
        "cli_prefix": cli,
        "store_status": "unavailable",
        "store_message": "",
        "recovery_command": None,
        "writable": False,
        "task_corrections_available": False,
        "verify_available": False,
        "repack_available": False,
        "optimize_available": False,
        "schema_version": None,
        "store_uuid": None,
        "generation": None,
        "projects": [],
        "tasks": [],
        "recent_tasks": [],
        "task_totals": {"total": 0, "with_artifacts": 0},
        "project_task_totals": {},
        "artifact_types": [],
        "tags": [],
        "counts": {"cards": 0, "versions": 0},
        "storage_stats": None,
    }

    def missing_overview():
        status, message, command = _missing_db_diagnosis(settings, database, cli_words, port)
        if status != "restore_required":
            _require_same_database(handler, locks, database)
        base.update(store_status=status, store_message=message, recovery_command=command)
        return base

    deep_lock = locks.overview_deep_lock if deep and locks is not None else None
    if deep_lock is not None and not deep_lock.acquire(timeout=10):
        raise ArtifactError("busy", "Глубокая диагностика хранилища уже выполняется; повторите запрос")
    try:
        try:
            lock_ctx = _workspace_lock(settings, database)
            lock_ctx.__enter__()
        except ArtifactError as exc:
            if exc.code == "not_found":
                if Path(database).exists():
                    _require_same_database(handler, locks, database)
                    raise
                return missing_overview()
            raise
        try:
            if settings is not None:
                try:
                    artifact_workspace.check_pending(settings)
                except ArtifactError as exc:
                    details = getattr(exc, "details", None) or {}
                    if details.get("phase") == "pending":
                        attempt = details.get("attempt_uuid") or "<attempt-uuid>"
                        resume_cmd = _exclusive_cli_command(
                            cli_words, port, ["artifact", "restore", "--resume-pending", str(attempt)]
                        )
                        base["store_status"] = "restore_pending"
                        base["store_message"] = (
                            f"Восстановление хранилища не завершено (попытка {attempt}). Завершите или отмените операцию: {resume_cmd}"
                        )
                        base["recovery_command"] = resume_cmd
                        return base
                    raise
            if not Path(database).exists():
                return missing_overview()
            _require_same_database(handler, locks, database)
            try:
                conn_ctx = closing(api.connect_workspace(database, readonly=True))
            except ArtifactError as exc:
                if exc.code in ("busy", "io_error"):
                    raise
                base["store_status"] = exc.code or "workspace_mismatch"
                base["store_message"] = str(exc)
                return base
            except api.MemoryError as exc:
                if store_busy(exc) or isinstance(exc.__cause__, (sqlite3.Error, OSError)):
                    raise
                if not Path(database).exists():
                    return missing_overview()
                else:
                    base["store_status"] = "uninitialized"
                    base["store_message"] = f"База workspace ещё не инициализирована. Выполните {init_cmd}."
                    base["recovery_command"] = init_cmd
                return base

            stats_args = None
            stats_sql_report = None
            with conn_ctx as conn:
                artifact_root = None
                with api.transaction(conn, write=False):
                    schema = conn.execute("PRAGMA user_version").fetchone()[0]
                    base["schema_version"] = schema
                    if schema == 0:
                        base["store_status"] = "uninitialized"
                        base["store_message"] = f"База workspace ещё не инициализирована. Выполните {init_cmd}."
                        base["recovery_command"] = init_cmd
                        return base
                    if schema > api.SCHEMA:
                        base["store_status"] = "unsupported_schema"
                        base["store_message"] = (
                            f"База использует более новую схему v{schema} (runtime поддерживает до v{api.SCHEMA}). Обновите Richi."
                        )
                        return base
                    try:
                        api.backend(conn)
                    except api.MemoryError as exc:
                        if store_busy(exc) or isinstance(exc.__cause__, (sqlite3.Error, OSError)):
                            raise
                        has_backend = conn.execute(
                            "SELECT value FROM metadata WHERE key = 'search_backend'"
                        ).fetchone()
                        if has_backend is None:
                            base["store_status"] = "uninitialized"
                            base["store_message"] = f"База workspace ещё не инициализирована. Выполните {init_cmd}."
                            base["recovery_command"] = init_cmd
                        else:
                            base["store_status"] = "corrupt_metadata"
                            base["store_message"] = str(exc)
                        return base

                    with storage.sql_deadline(conn):
                        base["projects"] = [
                            {"id": row["id"], "name": row["name"] or row["id"]}
                            for row in conn.execute("SELECT id, name FROM projects ORDER BY name COLLATE NOCASE, id")
                        ]
                        tasks_list, totals, proj_totals = _query_tasks(
                            conn, schema, api, limit=200, per_project_cap=25
                        )
                        base["tasks"] = tasks_list
                        base["task_totals"] = totals
                        base["project_task_totals"] = proj_totals
                        seen_recent = set()
                        per_proj = {}
                        recent = []
                        for item in tasks_list:
                            for pid in item.get("projects") or [item["project_id"]]:
                                if per_proj.get(pid, 0) < 4:
                                    per_proj[pid] = per_proj.get(pid, 0) + 1
                                    if item["id"] not in seen_recent:
                                        seen_recent.add(item["id"])
                                        recent.append(item)
                        base["recent_tasks"] = recent
                        if settings is None or getattr(settings, "data_dir", None) is None:
                            base["store_status"] = "unavailable"
                            base["store_message"] = "Хранилище артефактов доступно при запуске карты для зарегистрированного workspace."
                            base["optimize_available"] = bool(editing)
                        elif schema < 6:
                            base["store_status"] = "migration_required"
                            base["store_message"] = f"База использует схему {schema}. Выполните {migrate_cmd} для включения хранилища артефактов."
                            base["recovery_command"] = migrate_cmd
                            base["optimize_available"] = bool(editing)
                        else:
                            try:
                                record = artifact_workspace.registration(settings, conn)
                            except (ArtifactError, ConfigError) as exc:
                                base["store_status"] = getattr(exc, "code", None) or "registration_required"
                                base["store_message"] = str(exc)
                            else:
                                artifact_root = artifact_workspace.store_root(record)
                                base["store_uuid"] = record["uuid"]
                                base["generation"] = artifact_workspace.metadata(conn, "artifact_generation")
                                has_gen = schema >= 7 and artifact_workspace.has_task_generations(conn)
                                base["store_status"] = "legacy_schema_6" if schema == 6 else "ready"
                                base["writable"] = bool(editing) and schema >= 7
                                base["task_corrections_available"] = bool(editing) and has_gen
                                base["verify_available"] = bool(editing)
                                base["repack_available"] = bool(editing) and schema >= 7
                                base["optimize_available"] = bool(editing)
                                if schema == 6:
                                    base["store_message"] = (
                                        f"Каталог открыт на схеме 6 только для чтения. Для записи, коротких ссылок и переупаковки выполните {migrate_cmd}."
                                    )
                                    base["recovery_command"] = migrate_cmd
                                elif not has_gen:
                                    base["store_message"] = (
                                        f"Для отзыва и восстановления связей задач (unlink/reinstate) выполните {migrate_cmd}."
                                    )
                                    base["recovery_command"] = migrate_cmd
                                base["counts"] = {
                                    "cards": conn.execute("SELECT count(*) FROM artifact_catalog").fetchone()[0],
                                    "versions": conn.execute("SELECT count(*) FROM artifact_versions WHERE closed = 1").fetchone()[0],
                                }
                                base["artifact_types"] = [
                                    r[0]
                                    for r in conn.execute(
                                        "SELECT DISTINCT artifact_type FROM artifact_catalog WHERE artifact_type IS NOT NULL ORDER BY artifact_type"
                                    )
                                ]
                                tag_set = set()
                                for (raw_tags,) in conn.execute("SELECT tags FROM entities WHERE kind = 'artifact' AND tags IS NOT NULL"):
                                    try:
                                        parsed = json.loads(raw_tags)
                                    except ValueError:
                                        continue
                                    if isinstance(parsed, list):
                                        for item in parsed:
                                            if isinstance(item, str) and item:
                                                tag_set.add(item)
                                base["tags"] = sorted(tag_set, key=str.casefold)
                    if deep:
                        stats_args = SimpleNamespace(
                            action="stats",
                            deep=True,
                            files=True,
                            max_chars=32000,
                            project_path=None,
                            storage_workspace=workspace_name,
                            artifact_root=artifact_root,
                        )
                        stats_sql_report = storage.stats_sql(conn, stats_args, api, database)
                if stats_sql_report is not None:
                    base["storage_stats"] = storage.stats_files(stats_sql_report, stats_args, api, database)
            return base
        finally:
            lock_ctx.__exit__(None, None, None)
    finally:
        if deep_lock is not None:
            deep_lock.release()


def _safe_filename(name):
    cleaned = re.sub(r'[\x00-\x1f\x7f"\\/]+', "_", name).strip()
    return cleaned or "artifact.bin"


def _content_disposition(filename):
    safe = _safe_filename(filename)
    ascii_fallback = safe.encode("ascii", "replace").decode("ascii").replace("?", "_")
    encoded = quote(safe, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def _prepare_download_manifest(settings, uri, project, store_args, api):
    if settings is None or getattr(settings, "data_dir", None) is None:
        raise ArtifactError("unavailable", "Хранилище артефактов недоступно в этом режиме запуска")
    artifact_workspace.check_pending(settings)
    args = _command_args("download", uri=uri, project=project)
    with closing(api.connect_workspace(settings.database, readonly=True)) as conn:
        schema = conn.execute("PRAGMA user_version").fetchone()[0]
        if not 6 <= schema <= api.SCHEMA:
            raise ArtifactError("migration_required", "Run explicit richi migrate for artifact storage")
        record = artifact_workspace.registration(settings, conn)
        with api.transaction(conn, write=False):
            catalog = artifact_commands.scoped_catalog(conn, record, args, api)
            version, file = catalog.lookup(uri)
            artifact_id = version["entity_id"][9:]
            ver_num = version["version"]
            canonical_uri = catalog.uri(version, file["path"] if file else None)
            files = [file] if file else list(catalog.file_descriptors(version))
            if len(files) > artifact_objects.MAX_FILES:
                raise ArtifactError("limit_exceeded", "Слишком много файлов в манифесте версии")
            total_bytes = sum(row["size_bytes"] for row in files)
            if total_bytes > MAX_DOWNLOAD_BYTES:
                export_cmd = shlex.join([*_cli_words(store_args, settings), "artifact", "export", canonical_uri, "./exported-artifact"])
                raise ArtifactError(
                    "download_too_large",
                    f"Размер выгрузки ({total_bytes} Б) превышает браузерный порог 64 МиБ. Используйте CLI: {export_cmd}",
                    export_command=export_cmd,
                )
        return catalog, artifact_id, ver_num, file, files, total_bytes


def _serve_download(handler, settings, uri, project, check_only, store_args, locks, api):
    catalog, artifact_id, ver_num, file, files, total_bytes = _prepare_download_manifest(
        settings, uri, project, store_args, api
    )
    if file is not None:
        leaf = file["path"].rsplit("/", 1)[-1]
        filename = f"{artifact_id}-v{ver_num}-{leaf}"
        content_type = "application/octet-stream"
    else:
        filename = f"{artifact_id}-v{ver_num}.zip"
        content_type = "application/zip"

    if check_only:
        verify_bytes = total_bytes <= 8 * 1024 * 1024
        for row in files:
            sha = row["sha256"]
            expected = row["size_bytes"]
            target = artifact_objects.blob_path(catalog.root, sha)
            with artifact_objects.object_integrity(sha):
                if verify_bytes:
                    artifact_objects.verified(target, sha, expected)
                else:
                    with artifact_objects.regular(target) as stream:
                        stored = os.fstat(stream.fileno()).st_size
                        header = stream.read(4) if 0 < stored < expected else b""
                    if stored != 0 if expected == 0 else not (0 < stored <= expected):
                        raise ArtifactError("integrity_error", "Object has an unexpected stored length: " + sha)
                    if 0 < stored < expected:
                        if artifact_objects.bz2 is None:
                            raise ArtifactCodecUnavailable()
                        if len(header) < 4 or header[:3] != b"BZh" or not b"1" <= header[3:4] <= b"9":
                            raise ArtifactError("integrity_error", "Invalid compressed object stream: " + sha)
        handler.send_data(
            200,
            {"status": "ok", "filename": filename, "size_bytes": total_bytes, "file_count": len(files)},
        )
        return

    sem = locks.download_semaphore if locks is not None else None
    if sem is not None and not sem.acquire(blocking=False):
        raise ArtifactError("busy", "Превышен лимит одновременных скачиваний; повторите попытку")
    try:
        headers = (("Content-Disposition", _content_disposition(filename)),)
        with tempfile.TemporaryFile() as tmp:
            if file is not None:
                artifact_commands.read_published(catalog, file, sink=tmp)
            else:
                with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for row in files:
                        rel_path = artifact_objects.relative(row["path"])
                        info = zipfile.ZipInfo(filename=rel_path)
                        info.compress_type = zipfile.ZIP_DEFLATED
                        info.external_attr = 0o644 << 16
                        with archive.open(info, "w") as member:
                            artifact_commands.read_published(catalog, row, sink=member)
            length = tmp.tell()
            tmp.seek(0)
            handler.send_data(200, tmp, content_type, headers, length=length)
    finally:
        if sem is not None:
            sem.release()


def _build_storage_tree(settings, params, api):
    project = _optional_str(params.get("project"), "project", max_len=200)
    task = _optional_str(params.get("task"), "task", max_len=200)
    role = _optional_str(params.get("role"), "role", max_len=16)
    if role not in (None, "produced", "used"):
        raise ArtifactError("invalid_request", "role must be produced or used")
    kind = _optional_str(params.get("type"), "type", max_len=64)
    tag = params.get("tag") or None
    general = params.get("general", False)

    list_args = _command_args(
        "list",
        project=project,
        task=task,
        role=role,
        type=kind,
        tag=tag,
        general=general,
        all_versions=False,
        limit=MAX_TREE_CARDS,
    )

    def _enrich_tree_in_tx(conn, catalog, first_page):
        matched_rows = list(first_page.get("rows") or [])
        truncated = bool(first_page.get("has_more"))
        links_truncated = {"incoming": False, "outgoing": False}
        if not matched_rows:
            return {"status": "ok", "cards": [], "truncated": False, "files_truncated": False,
                    "links_truncated": links_truncated}

        with storage.sql_deadline(conn):
            matched_uris_by_card = {}
            ordered_ids = []
            for row in matched_rows:
                aid = row["artifact_id"]
                if aid not in matched_uris_by_card:
                    matched_uris_by_card[aid] = set()
                    ordered_ids.append(aid)
                matched_uris_by_card[aid].add(row["matched_version_uri"])

            entity_ids = ["artifact:" + aid for aid in ordered_ids]
            marks = ",".join("?" for _ in entity_ids)
            schema = conn.execute("PRAGMA user_version").fetchone()[0]
            store_uuid = artifact_workspace.metadata(conn, "artifact_store_uuid")
            active_table = "artifact_active_tasks" if schema >= 7 else "artifact_tasks"

            cards_meta = {}
            for aid in ordered_ids:
                meta = _card_metadata(conn, aid)
                if meta is not None:
                    cards_meta["artifact:" + aid] = meta

            versions_by_entity = {eid: [] for eid in entity_ids}
            version_uris = []
            expr, params = _version_activity_sql(catalog, project)
            for vrow in conn.execute(
                f"""SELECT v.entity_id, v.version, v.version_uid, v.parent_uid, v.project_id,
                           v.entry_path, v.commit_oid, v.created_at, {expr} AS active_use
                    FROM artifact_versions v
                    WHERE v.entity_id IN ({marks}) AND v.closed = 1
                    ORDER BY v.entity_id, v.version ASC""",
                (*params, *entity_ids),
            ):
                eid = vrow["entity_id"]
                vuid = vrow["version_uid"]
                vuri = artifact_objects.address(store_uuid, eid, vuid, None)
                version_uris.append(vuri)
                aid = eid[9:]
                versions_by_entity[eid].append({
                    "version": vrow["version"],
                    "version_uid": vuid,
                    "parent_uid": vrow["parent_uid"],
                    "version_uri": vuri,
                    "short_uri": None,
                    "project_id": vrow["project_id"],
                    "entry_path": vrow["entry_path"],
                    "commit_oid": vrow["commit_oid"],
                    "created_at": vrow["created_at"],
                    "active_use": bool(vrow["active_use"]),
                    "matched_in_scope": vuri in matched_uris_by_card.get(aid, ()),
                    "file_count": 0,
                    "files_truncated": False,
                    "tasks": [],
                    "outgoing": [],
                    "incoming": [],
                    "files": [],
                })

            short_map = artifact_shortlinks.existing_many(conn, version_uris)
            vmap = {}
            for eid, vlist in versions_by_entity.items():
                for v in vlist:
                    v["short_uri"] = short_map.get(v["version_uri"])
                    vmap[(eid, v["version_uid"])] = v

            task_sql = f"SELECT entity_id, version_uid, project_id, task_id, role FROM {active_table} WHERE entity_id IN ({marks})"
            task_params = list(entity_ids)
            if project:
                task_sql += " AND project_id = ?"
                task_params.append(project)
            task_rows_all = []
            for trow in conn.execute(task_sql + " ORDER BY role, task_id", tuple(task_params)):
                target_v = vmap.get((trow["entity_id"], trow["version_uid"]))
                if target_v is not None:
                    item = {
                        "task_id": trow["task_id"],
                        "project_id": trow["project_id"],
                        "role": trow["role"],
                    }
                    target_v["tasks"].append(item)
                    task_rows_all.append(item)
                    if task is not None and trow["task_id"] == task and (role is None or trow["role"] == role):
                        target_v["matched_in_scope"] = True
            _enrich_task_rows(conn, task_rows_all)

            files_count = 0
            files_truncated = False
            # Scan newest versions first so historical versions never starve latest manifests or later cards.
            for frow in conn.execute(
                f"""SELECT f.entity_id, f.version_uid, f.path, f.mime, f.sha256, b.size_bytes
                    FROM artifact_files f
                    JOIN artifact_versions v ON v.entity_id = f.entity_id AND v.version_uid = f.version_uid
                    JOIN artifact_blobs b ON b.sha256 = f.sha256
                    WHERE f.entity_id IN ({marks}) AND v.closed = 1
                    ORDER BY v.version DESC, f.entity_id ASC, f.path ASC""",
                tuple(entity_ids),
            ):
                target_v = vmap.get((frow["entity_id"], frow["version_uid"]))
                if target_v is None:
                    continue
                target_v["file_count"] += 1
                if files_count >= MAX_TREE_FILES or len(target_v["files"]) >= MAX_FILES_PER_TREE_VERSION:
                    files_truncated = True
                    target_v["files_truncated"] = True
                    continue
                files_count += 1
                target_v["files"].append({
                    "path": frow["path"],
                    "size_bytes": frow["size_bytes"],
                    "mime": frow["mime"],
                    "sha256": frow["sha256"],
                    "file_uri": artifact_objects.address(store_uuid, frow["entity_id"], frow["version_uid"], frow["path"]),
                })

            project_param = (project,) if project else ()
            external = ("NOT EXISTS (SELECT 1 FROM artifact_projects p WHERE p.entity_id=l.dst_id AND p.project_id=?)"
                        if project else "0")
            for index, lrow in enumerate(conn.execute(
                f"""SELECT {external} AS external_project, l.src_id, l.src_version_uid, l.src_path,
                           l.dst_id, l.dst_version_uid, l.dst_path,
                           de.title AS dst_title, dv.version AS dst_ver
                    FROM artifact_file_links l
                    JOIN entities de ON de.id = l.dst_id
                    JOIN artifact_versions dv ON dv.entity_id = l.dst_id AND dv.version_uid = l.dst_version_uid
                    WHERE l.src_id IN ({marks})
                    LIMIT ?""",
                (*project_param, *entity_ids, MAX_TREE_LINKS + 1),
            )):
                if index == MAX_TREE_LINKS:
                    links_truncated["outgoing"] = True
                    break
                src_v = vmap.get((lrow["src_id"], lrow["src_version_uid"]))
                if src_v is None:
                    continue
                ext = bool(lrow["external_project"])
                src_v["outgoing"].append({
                    "src_path": lrow["src_path"],
                    "target_uri": artifact_objects.address(store_uuid, lrow["dst_id"], lrow["dst_version_uid"], lrow["dst_path"]),
                    "external_project": ext,
                    "artifact_id": None if ext else lrow["dst_id"][9:],
                    "card_title": None if ext else lrow["dst_title"],
                    "version": None if ext else lrow["dst_ver"],
                    "path": None if ext else lrow["dst_path"],
                })

            for index, lrow in enumerate(conn.execute(
                f"""SELECT l.src_id, l.src_version_uid, l.src_path,
                           l.dst_id, l.dst_version_uid, l.dst_path,
                           se.title AS src_title, sv.version AS src_ver
                    FROM artifact_file_links l
                    JOIN entities se ON se.id = l.src_id
                    JOIN artifact_versions sv ON sv.entity_id = l.src_id AND sv.version_uid = l.src_version_uid
                    WHERE l.dst_id IN ({marks}) AND sv.closed = 1{_incoming_project_scope(project)}
                    LIMIT ?""",
                (*entity_ids, *project_param, MAX_TREE_LINKS + 1),
            )):
                if index == MAX_TREE_LINKS:
                    links_truncated["incoming"] = True
                    break
                dst_v = vmap.get((lrow["dst_id"], lrow["dst_version_uid"]))
                if dst_v is None:
                    continue
                dst_v["incoming"].append({
                    "dst_path": lrow["dst_path"],
                    "source_uri": artifact_objects.address(store_uuid, lrow["src_id"], lrow["src_version_uid"], lrow["src_path"]),
                    "external_project": False,
                    "artifact_id": lrow["src_id"][9:],
                    "card_title": lrow["src_title"],
                    "version": lrow["src_ver"],
                    "path": lrow["src_path"],
                })

        cards_out = []
        for aid in ordered_ids:
            eid = "artifact:" + aid
            meta = cards_meta.get(eid)
            vlist = versions_by_entity.get(eid) or []
            if meta is None or not vlist:
                continue
            latest_v = vlist[-1]
            cards_out.append({
                **meta,
                "latest_version": latest_v["version"],
                "latest_version_uri": latest_v["version_uri"],
                "version_count": len(vlist),
                "has_forks": any(v["active_use"] for v in vlist[:-1]),
                "versions": vlist,
            })

        return {
            "status": "ok",
            "cards": cards_out,
            "truncated": truncated,
            "files_truncated": files_truncated,
            "links_truncated": links_truncated,
        }

    return artifact_commands.run(settings, list_args, api, enrich=_enrich_tree_in_tx)


def _require_settings(settings):
    if settings is None or getattr(settings, "data_dir", None) is None:
        raise ArtifactError("unavailable", "Операции хранилища артефактов требуют привязанной конфигурации workspace")


def handle_get(handler, url, *, settings, database, workspace, store_args, locks=None, store_key=None, api):
    editing = handler.edit_key()
    if editing is None:
        return
    if not _check_store_header(handler, store_key):
        return
    try:
        path = url.path
        if path == "/api/storage/overview":
            params = _parse_query(url.query, {"deep"}, bools=("deep",))
            payload = _read_overview(
                handler, settings, database, workspace, store_args,
                editing, params.get("deep", False), locks, store_key, api
            )
            handler.send_data(200, payload)
            return
        if path == "/api/storage/tasks":
            params = _parse_query(
                url.query,
                {"project", "q", "with_artifacts", "limit"},
                ints=("limit",),
                bools=("with_artifacts",),
            )
            proj = _optional_str(params.get("project"), "project", max_len=200)
            q_str = _optional_str(params.get("q"), "q", max_len=200, allow_empty=True) or ""
            lim = _bounded_int(params.get("limit", 30), 1, 100, "limit")
            empty_tasks = {"status": "ok", "tasks": [], "totals": {"total": 0, "with_artifacts": 0}}
            try:
                with _workspace_lock(settings, database):
                    if settings is not None:
                        artifact_workspace.check_pending(settings)
                    _require_same_database(handler, locks, database)
                    with closing(api.connect_workspace(database, readonly=True)) as conn:
                        with api.transaction(conn, write=False), storage.sql_deadline(conn):
                            schema = conn.execute("PRAGMA user_version").fetchone()[0]
                            if schema == 0 or schema > api.SCHEMA:
                                handler.send_data(200, empty_tasks)
                                return
                            api.backend(conn)
                            rows, totals, _ = _query_tasks(
                                conn,
                                schema,
                                api,
                                project=proj,
                                query=q_str,
                                with_artifacts=params.get("with_artifacts", False),
                                limit=lim,
                            )
            except ArtifactError as exc:
                if exc.code == "not_found":
                    _require_same_database(handler, locks, database)
                    handler.send_data(200, empty_tasks)
                    return
                raise
            except api.MemoryError as exc:
                if store_busy(exc) or isinstance(exc.__cause__, (sqlite3.Error, OSError)):
                    raise
                handler.send_data(200, empty_tasks)
                return
            handler.send_data(200, {"status": "ok", "tasks": rows, "totals": totals})
            return

        _require_settings(settings)
        with _workspace_lock(settings, database):
            artifact_workspace.check_pending(settings)
            _require_same_database(handler, locks, database)
            if path == "/api/storage/citation-membership":
                params = _parse_query(url.query, {"project", "uri", "sha256"})
                project = _required_str(params.get("project"), "project", max_len=200)
                citation = {"reference": _required_str(params.get("uri"), "uri", max_len=MAX_ARTIFACT_URI)}
                if "sha256" in params:
                    citation["sha256"] = _required_str(params["sha256"], "sha256", max_len=64)
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    schema = conn.execute("PRAGMA user_version").fetchone()[0]
                    if not 6 <= schema <= api.SCHEMA:
                        raise ArtifactError("migration_required", "Unsupported artifact catalog schema")
                    artifact_workspace.registration(settings, conn)
                    if not conn.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone():
                        raise ArtifactError("not_found", "Исходный проект не найден")
                    artifact_shortlinks.annotate_sources(conn, [citation], project, schema)
                if "in_project" not in citation:
                    raise ArtifactError("not_found", "Не удалось подтвердить ссылку на артефакт в этом хранилище")
                handler.send_data(200, {"member": citation["in_project"]})
                return
            if path == "/api/storage/task-membership":
                params = _parse_query(url.query, {"project", "task"})
                project = _required_str(params.get("project"), "project", max_len=200)
                task = _required_str(params.get("task"), "task", max_len=200)
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    member = conn.execute(
                        """SELECT 1 FROM entry_projects ep JOIN entries e ON e.id=ep.entry_id
                           WHERE ep.project_id=? AND ep.entry_id=? AND e.kind='task' AND e.knowledge_state <> 'superseded'""",
                        (project, task),
                    ).fetchone()
                handler.send_data(200, {"member": member is not None})
                return
            if path == "/api/storage/tree":
                params = _parse_query(
                    url.query,
                    {"project", "task", "role", "type", "tag", "general"},
                    bools=("general",),
                )
                handler.send_data(200, _build_storage_tree(settings, params, api))
                return
            if path == "/api/artifacts/list":
                params = _parse_query(
                    url.query,
                    {"project", "task", "role", "type", "tag", "general", "id", "all_versions", "count", "after", "limit"},
                    ints=("limit",),
                    bools=("general", "all_versions", "count"),
                )
                limit = _bounded_int(params.get("limit", 50), 1, 200, "limit")
                role = _optional_str(params.get("role"), "role", max_len=16)
                if role not in (None, "produced", "used"):
                    raise ArtifactError("invalid_request", "role must be produced or used")
                args = _command_args(
                    "list",
                    project=_optional_str(params.get("project"), "project", max_len=200),
                    task=_optional_str(params.get("task"), "task", max_len=200),
                    role=role,
                    type=_optional_str(params.get("type"), "type", max_len=64),
                    tag=params.get("tag") or None,
                    general=params.get("general", False),
                    id=_optional_str(params.get("id"), "id", max_len=200),
                    all_versions=params.get("all_versions", False),
                    count=params.get("count", False),
                    after=_optional_str(params.get("after"), "after", max_len=512),
                    limit=limit,
                )
                enrich_fn = None if args.count else _enrich_list_in_tx
                handler.send_data(200, artifact_commands.run(settings, args, api, enrich=enrich_fn))
                return
            if path == "/api/artifacts/suggest":
                params = _parse_query(
                    url.query,
                    {"prefix", "project", "task", "role", "type", "tag", "general", "all_versions", "limit"},
                    ints=("limit",),
                    bools=("general", "all_versions"),
                )
                prefix = api.string(params.get("prefix"), "prefix")
                role = _optional_str(params.get("role"), "role", max_len=16)
                if role not in (None, "produced", "used"):
                    raise ArtifactError("invalid_request", "role must be produced or used")
                args = _command_args(
                    "suggest",
                    prefix=prefix,
                    project=_optional_str(params.get("project"), "project", max_len=200),
                    task=_optional_str(params.get("task"), "task", max_len=200),
                    role=role,
                    type=_optional_str(params.get("type"), "type", max_len=64),
                    tag=params.get("tag") or None,
                    general=params.get("general", False),
                    all_versions=params.get("all_versions", False),
                    limit=_bounded_int(params.get("limit", 10), 1, 50, "limit"),
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/artifacts/show":
                params = _parse_query(
                    url.query,
                    {"uri", "section", "project", "after", "limit"},
                    ints=("limit",),
                )
                uri = _required_str(params.get("uri"), "uri", max_len=MAX_ARTIFACT_URI)
                section = _optional_str(params.get("section"), "section", max_len=32)
                if section not in (None, "files", "versions", "tasks", "task-history", "outgoing", "incoming"):
                    raise ArtifactError("invalid_request", "Unsupported artifact section")
                args = _command_args(
                    "show",
                    uri=uri,
                    section=section,
                    project=_optional_str(params.get("project"), "project", max_len=200),
                    after=_optional_str(params.get("after"), "after",
                                        max_len=MAX_HISTORY_CURSOR if section == "task-history" else 512),
                    limit=_bounded_int(params.get("limit", 100), 1, 200, "limit"),
                )
                handler.send_data(200, artifact_commands.run(settings, args, api, enrich=_enrich_show_in_tx))
                return
            if path == "/api/artifacts/diff":
                params = _parse_query(
                    url.query,
                    {"before", "after_version", "project", "after", "limit"},
                    ints=("limit",),
                )
                args = _command_args(
                    "diff",
                    before=_required_str(params.get("before"), "before", max_len=MAX_ARTIFACT_URI),
                    after_version=_required_str(params.get("after_version"), "after_version", max_len=MAX_ARTIFACT_URI),
                    project=_optional_str(params.get("project"), "project", max_len=200),
                    after=_optional_str(params.get("after"), "after", max_len=512),
                    limit=_bounded_int(params.get("limit", 100), 1, 200, "limit"),
                )
                handler.send_data(200, artifact_commands.run(settings, args, api, enrich=_enrich_diff_in_tx))
                return
            if path == "/api/artifacts/content":
                params = _parse_query(url.query, {"uri", "project", "max_bytes"}, ints=("max_bytes",))
                args = _command_args(
                    "cat",
                    uri=_required_str(params.get("uri"), "uri", max_len=MAX_ARTIFACT_URI),
                    project=_optional_str(params.get("project"), "project", max_len=200),
                    max_bytes=_bounded_int(params.get("max_bytes", 65536), 1, 65536, "max_bytes"),
                    max_chars=96000,
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/artifacts/download":
                params = _parse_query(url.query, {"uri", "project", "check"}, bools=("check",))
                uri = _required_str(params.get("uri"), "uri", max_len=MAX_ARTIFACT_URI)
                project = _optional_str(params.get("project"), "project", max_len=200)
                _serve_download(
                    handler, settings, uri, project,
                    params.get("check", False), store_args, locks, api
                )
                return
    except (ConnectionError, socket.timeout):
        raise
    except (ArtifactError, MemoryError, ConfigError, sqlite3.Error, OSError) as exc:
        if getattr(handler, "answered", False):
            raise
        status, payload = _error_response(exc)
        handler.send_data(status, payload)


def handle_post(handler, path, body, *, settings, database, workspace=None, locks=None, write_lock=None, store_key=None, api):
    if not isinstance(body, dict):
        handler.send_data(400, {"error": "Expected a JSON object", "code": "invalid_request"})
        return
    if not _check_store_header(handler, store_key):
        return
    if not handler.require_edit_key():
        return

    apply_changes = False
    if path == "/api/storage/optimize":
        apply_changes = body.get("apply", False)
        if type(apply_changes) is not bool:
            handler.send_data(400, {"error": "apply must be a boolean", "code": "invalid_request"})
            return

    active_lock = None
    blocking_wait = False
    if locks is not None:
        if path in CATALOG_MUTATION_PATHS:
            active_lock = locks.catalog_write_lock
            blocking_wait = True
        elif path in {"/api/storage/verify", "/api/storage/repack"} or (path == "/api/storage/optimize" and apply_changes):
            active_lock = locks.maintenance_lock
            blocking_wait = False
        elif path == "/api/storage/optimize":
            active_lock = locks.overview_deep_lock
            blocking_wait = True
    elif write_lock is not None:
        active_lock = write_lock
        blocking_wait = True

    if active_lock is not None:
        acquired = active_lock.acquire(timeout=10) if blocking_wait else active_lock.acquire(blocking=False)
        if not acquired:
            handler.send_data(503, {"error": "Другая операция хранилища ещё выполняется; повторите запрос", "code": "busy"})
            return

    cancel = getattr(getattr(handler, "server", None), "closing", None)
    try:
        if blocking_wait and active_lock is not None and not handler.require_edit_key():
            return
        with _workspace_lock(settings, database):
            if settings is not None:
                artifact_workspace.check_pending(settings)
            _require_same_database(handler, locks, database)
            if path == "/api/storage/optimize":
                opt_args = SimpleNamespace(
                    action="optimize", apply=apply_changes, max_chars=16000, project_path=None, storage_workspace=workspace
                )
                try:
                    with closing(api.connect_workspace(database, readonly=not apply_changes)) as conn:
                        handler.send_data(200, storage.run(conn, opt_args, api, database))
                except api.MemoryError as exc:
                    if not exc.code:
                        raise ArtifactError("unavailable", str(exc)) from exc
                    raise
                return
            _require_settings(settings)
            if path == "/api/artifacts/tag":
                add_tags = api.string_list(body["add"], "add") if body.get("add") is not None else []
                remove_tags = api.string_list(body["remove"], "remove") if body.get("remove") is not None else []
                if not add_tags and not remove_tags:
                    raise ArtifactError("invalid_request", "Specify at least one tag to add or remove")
                args = _command_args(
                    "tag",
                    id=_required_str(body.get("id"), "id", max_len=200),
                    project=_optional_str(body.get("project"), "project", max_len=200),
                    add=add_tags,
                    remove=remove_tags,
                    expected_updated_at=_required_str(body.get("expected_updated_at"), "expected_updated_at", max_len=64),
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/artifacts/link":
                role = _optional_str(body.get("role"), "role", max_len=16)
                if role not in (None, "used"):
                    raise ArtifactError("invalid_request", "role must be used when linking a task")
                args = _command_args(
                    "link",
                    target=_required_str(body.get("target"), "target", max_len=MAX_ARTIFACT_URI),
                    project=_required_str(body.get("project"), "project", max_len=200),
                    task=_optional_str(body.get("task"), "task", max_len=200),
                    role=role,
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path in {"/api/artifacts/unlink", "/api/artifacts/reinstate"}:
                action = "unlink" if path.endswith("/unlink") else "reinstate"
                rev = body.get("expected_revision")
                if type(rev) is not int or not 0 <= rev <= 2**63 - 1:
                    raise ArtifactError("invalid_request", "expected_revision must be a non-negative integer")
                args = _command_args(
                    action,
                    uri=_required_str(body.get("uri"), "uri", max_len=MAX_ARTIFACT_URI),
                    project=_required_str(body.get("project"), "project", max_len=200),
                    task=_required_str(body.get("task"), "task", max_len=200),
                    role="used",
                    expected_revision=rev,
                    expected_generation=_required_str(body.get("expected_generation"), "expected_generation", max_len=64),
                    reason=_required_str(body.get("reason"), "reason", max_len=300),
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/artifacts/shorten":
                args = _command_args(
                    "shorten",
                    uri=_required_str(body.get("uri"), "uri", max_len=MAX_ARTIFACT_URI),
                    project=_optional_str(body.get("project"), "project", max_len=200),
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/storage/verify":
                args = _command_args(
                    "verify",
                    uri=_optional_str(body.get("uri"), "uri", max_len=MAX_ARTIFACT_URI),
                    project=_optional_str(body.get("project"), "project", max_len=200),
                    cancel=cancel,
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/storage/repack":
                raw = body.get("raw", False)
                if type(raw) is not bool:
                    raise ArtifactError("invalid_request", "raw must be a boolean")
                args = _command_args(
                    "repack",
                    raw=raw,
                    project=_optional_str(body.get("project"), "project", max_len=200),
                    cancel=cancel,
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
    except (ConnectionError, socket.timeout):
        raise
    except (ArtifactError, MemoryError, ConfigError, sqlite3.Error, OSError) as exc:
        if getattr(handler, "answered", False):
            raise
        status, payload = _error_response(exc)
        handler.send_data(status, payload)
    finally:
        if active_lock is not None:
            active_lock.release()
