"""HTTP endpoints for the workspace artifact catalog, viewer and storage control panel."""

import base64
from contextlib import closing, contextmanager
import hashlib
import io
import json
from pathlib import Path
import re
import shlex
import sqlite3
from types import SimpleNamespace
from urllib.parse import parse_qs, quote
import zipfile

from . import (
    artifact_commands,
    artifact_objects,
    artifact_shortlinks,
    artifact_workspace,
    storage,
)
from .errors import ArtifactError, MemoryError, store_busy


STATIC_ASSETS = {
    "/storage-panel.css": "text/css; charset=utf-8",
    "/storage-panel.js": "text/javascript; charset=utf-8",
}

GET_PATHS = frozenset({
    "/api/storage/overview",
    "/api/storage/tasks",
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

POST_PATHS = frozenset({
    "/api/artifacts/tag",
    "/api/artifacts/link",
    "/api/artifacts/unlink",
    "/api/artifacts/reinstate",
    "/api/artifacts/shorten",
    "/api/storage/verify",
    "/api/storage/repack",
    "/api/storage/optimize",
})

QUERY_LIMIT = 8192
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024

_STATUS_BY_CODE = {
    "not_found": 404,
    "invalid_reference": 400,
    "invalid_path": 400,
    "project_mismatch": 400,
    "budget_too_small": 400,
    "invalid_request": 400,
    "limit_exceeded": 413,
    "download_too_large": 413,
    "busy": 503,
    "io_error": 503,
    "unavailable": 503,
}


def _http_status(code):
    if code in _STATUS_BY_CODE:
        return _STATUS_BY_CODE[code]
    if code:
        return 409
    return 400


def _error_response(exc):
    if store_busy(exc):
        return 503, {"error": "Хранилище занято другой операцией; повторите запрос", "code": "busy"}
    code = getattr(exc, "code", None) or "invalid_request"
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
        if _has_control_chars(raw):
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
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _existing_short_uri(conn, canonical_uri):
    if not isinstance(canonical_uri, str) or not canonical_uri.startswith("richi://artifact/"):
        return None
    digest = base64.urlsafe_b64encode(hashlib.sha256(canonical_uri.encode("utf-8")).digest()).decode("ascii").rstrip("=")
    for length in artifact_shortlinks.TOKEN_LENGTHS:
        token = digest[:length]
        stored = artifact_workspace.metadata(conn, artifact_shortlinks.KEY_PREFIX + token)
        if stored == canonical_uri:
            return artifact_shortlinks.PREFIX + token
        if stored is None:
            return None
    return None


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
    marks = ",".join("?" for _ in task_ids)
    titles = {
        r["id"]: r["title"]
        for r in conn.execute(
            f"SELECT id, title FROM entries WHERE id IN ({marks}) AND knowledge_state <> 'superseded'",
            tuple(task_ids),
        )
    }
    for row in rows:
        tid = row.get("task_id")
        if tid in titles:
            row["task_title"] = titles[tid]


def _enrich_file_links(conn, rows, store_uuid, key_name):
    if not rows or not store_uuid:
        return
    for row in rows:
        uri = row.get(key_name)
        if not isinstance(uri, str):
            continue
        row["short_uri"] = _existing_short_uri(conn, uri)
        if row.get("external_project"):
            continue
        try:
            entity_id, version_uid, path = artifact_objects.parse(uri, store_uuid)
        except ArtifactError:
            continue
        info = conn.execute(
            """SELECT e.title, v.version
               FROM entities e JOIN artifact_versions v ON v.entity_id = e.id
               WHERE e.id = ? AND v.version_uid = ?""",
            (entity_id, version_uid),
        ).fetchone()
        if info is not None:
            row["artifact_id"] = entity_id[9:]
            row["card_title"] = info["title"]
            row["version"] = info["version"]
            row["path"] = path
            row["version_uri"] = artifact_objects.address(store_uuid, entity_id, version_uid, None)


def _enrich_show_payload(settings, payload, api):
    artifact_id = payload.get("artifact_id")
    if not isinstance(artifact_id, str):
        return payload
    with closing(api.connect_workspace(settings.database, readonly=True)) as conn:
        with api.transaction(conn, write=False):
            store_uuid = artifact_workspace.metadata(conn, "artifact_store_uuid")
            meta = _card_metadata(conn, artifact_id)
            if meta is not None:
                payload["card"] = meta
            version_uri = payload.get("version_uri")
            if isinstance(version_uri, str):
                payload["short_uri"] = _existing_short_uri(conn, version_uri)
            file_obj = payload.get("file")
            if isinstance(file_obj, dict) and isinstance(file_obj.get("uri"), str):
                file_obj["short_uri"] = _existing_short_uri(conn, file_obj["uri"])
            if isinstance(payload.get("versions"), list):
                for item in payload["versions"]:
                    if isinstance(item, dict) and isinstance(item.get("version_uri"), str):
                        item["short_uri"] = _existing_short_uri(conn, item["version_uri"])
            if isinstance(payload.get("tasks"), list):
                _enrich_task_rows(conn, payload["tasks"])
            if isinstance(payload.get("task-history"), list):
                _enrich_task_rows(conn, payload["task-history"])
            if isinstance(payload.get("outgoing"), list):
                _enrich_file_links(conn, payload["outgoing"], store_uuid, "target_uri")
            if isinstance(payload.get("incoming"), list):
                _enrich_file_links(conn, payload["incoming"], store_uuid, "source_uri")
    return payload


def _enrich_diff_payload(settings, payload, api):
    uses = payload.get("uses")
    if not isinstance(uses, list) or not uses:
        return payload
    with closing(api.connect_workspace(settings.database, readonly=True)) as conn:
        with api.transaction(conn, write=False):
            store_uuid = artifact_workspace.metadata(conn, "artifact_store_uuid")
            _enrich_file_links(conn, uses, store_uuid, "target_uri")
    return payload


def _enrich_list_payload(settings, payload, api):
    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows:
        return payload
    with closing(api.connect_workspace(settings.database, readonly=True)) as conn:
        with api.transaction(conn, write=False):
            for row in rows:
                matched = row.get("matched_version_uri")
                if isinstance(matched, str):
                    row["short_uri"] = _existing_short_uri(conn, matched)
    return payload


@contextmanager
def _workspace_lock(settings, database):
    target = settings if settings is not None else SimpleNamespace(database=Path(database))
    with artifact_workspace.operation_lock(target, exclusive=False, create=False):
        yield


def _cli_prefix(store_args):
    return shlex.join(["richi", *(store_args or ())])


def _norm_fold(value):
    return str(value or "").casefold().replace("ё", "е")


def _task_artifact_counts(conn, schema, api):
    if schema < 6 or not api.graph.has_artifacts(conn):
        return {}
    active_table = "artifact_active_tasks" if schema >= 7 else "artifact_tasks"
    counts = {}
    for row in conn.execute(
        f"""SELECT t.project_id, t.task_id,
                   count(DISTINCT t.entity_id) AS artifact_count,
                   count(DISTINCT CASE WHEN t.role = 'produced' THEN t.entity_id END) AS produced_count,
                   count(DISTINCT CASE WHEN t.role = 'used' THEN t.entity_id END) AS used_count
            FROM {active_table} t
            JOIN artifact_versions v ON v.entity_id = t.entity_id AND v.version_uid = t.version_uid
            WHERE v.closed = 1
            GROUP BY t.project_id, t.task_id"""
    ):
        counts[(row["project_id"], row["task_id"])] = (
            row["artifact_count"],
            row["produced_count"],
            row["used_count"],
        )
    return counts


def _query_tasks(conn, schema, api, *, project=None, query="", with_artifacts=False, limit=40):
    if schema < 1:
        return [], {"total": 0, "with_artifacts": 0}
    counts = _task_artifact_counts(conn, schema, api)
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
    for row in conn.execute(sql, params):
        tid = row["id"]
        pid = row["project_id"]
        ac, pc, uc = counts.get((pid, tid), (0, 0, 0))
        existing = grouped.get(tid)
        if existing is None:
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
            }
            ordered_ids.append(tid)
        else:
            if pid not in existing["projects"]:
                existing["projects"].append(pid)
            existing["artifact_count"] += ac
            existing["produced_count"] += pc
            existing["used_count"] += uc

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
    # Prioritize tasks with artifacts first when no search query is typed, preserving updated_at DESC within each group
    if not tokens:
        matched.sort(key=lambda item: (item["artifact_count"] == 0,))
    return matched[:limit], {"total": total_in_scope, "with_artifacts": total_with_artifacts}


def _read_overview(settings, database, workspace_name, store_args, editing, deep, api):
    cli = _cli_prefix(store_args)
    base = {
        "status": "ok",
        "editing": bool(editing),
        "workspace": workspace_name,
        "cli_prefix": cli,
        "store_status": "unavailable",
        "store_message": "",
        "schema_version": None,
        "store_uuid": None,
        "generation": None,
        "projects": [],
        "tasks": [],
        "recent_tasks": [],
        "task_totals": {"total": 0, "with_artifacts": 0},
        "artifact_types": [],
        "tags": [],
        "counts": {"cards": 0, "versions": 0},
        "storage_stats": None,
    }
    try:
        lock_ctx = _workspace_lock(settings, database)
        stack_lock = lock_ctx.__enter__()
    except ArtifactError as exc:
        if exc.code == "not_found":
            base["store_status"] = "uninitialized"
            base["store_message"] = f"База workspace ещё не инициализирована. Выполните {cli} init."
            return base
        raise
    try:
        try:
            conn_ctx = closing(api.connect_workspace(database, readonly=True))
        except api.MemoryError:
            base["store_status"] = "uninitialized"
            base["store_message"] = f"База workspace ещё не инициализирована. Выполните {cli} init."
            return base
        with conn_ctx as conn:
            artifact_root = None
            with api.transaction(conn, write=False):
                schema = conn.execute("PRAGMA user_version").fetchone()[0]
                base["schema_version"] = schema
                if schema == 0:
                    base["store_status"] = "uninitialized"
                    base["store_message"] = f"База workspace ещё не инициализирована. Выполните {cli} init."
                    return base
                if schema > api.SCHEMA:
                    base["store_status"] = "unsupported_schema"
                    base["store_message"] = (
                        f"База использует более новую схему v{schema} (runtime поддерживает до v{api.SCHEMA}). Обновите Richi."
                    )
                    return base
                try:
                    api.backend(conn)
                except api.MemoryError:
                    base["store_status"] = "uninitialized"
                    base["store_message"] = f"База workspace ещё не инициализирована. Выполните {cli} init."
                    return base
                base["projects"] = [
                    {"id": row["id"], "name": row["name"] or row["id"]}
                    for row in conn.execute("SELECT id, name FROM projects ORDER BY name COLLATE NOCASE, id")
                ]
                tasks_list, totals = _query_tasks(conn, schema, api, limit=80)
                base["tasks"] = tasks_list
                base["task_totals"] = totals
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
                if settings is None:
                    base["store_status"] = "unavailable"
                    base["store_message"] = "Хранилище артефактов доступно при запуске карты для зарегистрированного workspace."
                elif schema < 6:
                    base["store_status"] = "migration_required"
                    base["store_message"] = f"База использует схему {schema}. Выполните {cli} migrate для включения хранилища артефактов."
                else:
                    try:
                        artifact_workspace.check_pending(settings)
                        record = artifact_workspace.registration(settings, conn)
                    except ArtifactError as exc:
                        base["store_status"] = exc.code or "registration_required"
                        base["store_message"] = str(exc)
                    else:
                        artifact_root = artifact_workspace.store_root(record)
                        base["store_uuid"] = record["uuid"]
                        base["generation"] = artifact_workspace.metadata(conn, "artifact_generation")
                        base["store_status"] = "legacy_schema_6" if schema == 6 else "ready"
                        if schema == 6:
                            base["store_message"] = (
                                f"Каталог открыт на схеме 6 только для чтения. Для записи, коротких ссылок и переупаковки выполните {cli} migrate."
                            )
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
                    artifact_root=artifact_root,
                )
                base["storage_stats"] = storage.run(conn, stats_args, api, database)
        return base
    finally:
        lock_ctx.__exit__(None, None, None)


def _safe_filename(name):
    cleaned = re.sub(r'[\x00-\x1f\x7f"\\/]+', "_", name).strip()
    return cleaned or "artifact.bin"


def _content_disposition(filename):
    safe = _safe_filename(filename)
    ascii_fallback = safe.encode("ascii", "replace").decode("ascii").replace("?", "_")
    encoded = quote(safe, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def _build_download(settings, uri, project, store_args, api):
    if settings is None:
        raise ArtifactError("unavailable", "Хранилище артефактов недоступно в этом режиме запуска")
    artifact_workspace.check_pending(settings)
    args = _command_args("show", uri=uri, project=project)
    with closing(api.connect_workspace(settings.database, readonly=True)) as conn:
        schema = conn.execute("PRAGMA user_version").fetchone()[0]
        if schema not in (6, api.SCHEMA):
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
                export_cmd = shlex.join(["richi", *(store_args or ()), "artifact", "export", canonical_uri, "./exported-artifact"])
                raise ArtifactError(
                    "download_too_large",
                    f"Размер выгрузки ({total_bytes} Б) превышает браузерный порог 64 МиБ. Используйте CLI: {export_cmd}",
                    export_command=export_cmd,
                )
        if file is not None:
            with io.BytesIO() as buf:
                artifact_commands.read_published(catalog, file, sink=buf)
                leaf = file["path"].rsplit("/", 1)[-1]
                return f"{artifact_id}-v{ver_num}-{leaf}", "application/octet-stream", buf.getvalue()
        with io.BytesIO() as buf:
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for row in files:
                    rel_path = artifact_objects.relative(row["path"])
                    with io.BytesIO() as file_buf:
                        artifact_commands.read_published(catalog, row, sink=file_buf)
                        info = zipfile.ZipInfo(filename=rel_path)
                        info.compress_type = zipfile.ZIP_DEFLATED
                        info.external_attr = 0o644 << 16
                        archive.writestr(info, file_buf.getvalue())
            return f"{artifact_id}-v{ver_num}.zip", "application/zip", buf.getvalue()


def _build_storage_tree(settings, params, api):
    project = _optional_str(params.get("project"), "project", max_len=200)
    task = _optional_str(params.get("task"), "task", max_len=200)
    role = _optional_str(params.get("role"), "role", max_len=16)
    if role not in (None, "produced", "used"):
        raise ArtifactError("invalid_request", "role must be produced or used")
    kind = _optional_str(params.get("type"), "type", max_len=64)
    tag = _optional_str(params.get("tag"), "tag", max_len=200)
    general = params.get("general", False)

    # Delegate exact card scope & visibility filtering to artifact_commands.list (up to MAX_TREE_CARDS distinct cards)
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
    first_page = artifact_commands.run(settings, list_args, api)
    matched_rows = list(first_page.get("rows") or [])
    truncated = bool(first_page.get("has_more"))
    if not matched_rows:
        return {"status": "ok", "cards": [], "truncated": False, "files_truncated": False}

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

    with closing(api.connect_workspace(settings.database, readonly=True)) as conn:
        with api.transaction(conn, write=False):
            schema = conn.execute("PRAGMA user_version").fetchone()[0]
            store_uuid = artifact_workspace.metadata(conn, "artifact_store_uuid")
            active_table = "artifact_active_tasks" if schema >= 7 else "artifact_tasks"

            visible_entities = None
            if project:
                visible_entities = {
                    r[0]
                    for r in conn.execute(
                        "SELECT entity_id FROM artifact_projects WHERE project_id = ?",
                        (project,),
                    )
                }

            cards_meta = {}
            for aid in ordered_ids:
                meta = _card_metadata(conn, aid)
                if meta is not None:
                    cards_meta["artifact:" + aid] = meta

            versions_by_entity = {eid: [] for eid in entity_ids}
            all_version_keys = []
            for vrow in conn.execute(
                f"""SELECT entity_id, version, version_uid, parent_uid, project_id, entry_path, commit_oid, created_at
                    FROM artifact_versions
                    WHERE entity_id IN ({marks}) AND closed = 1
                    ORDER BY entity_id, version ASC""",
                tuple(entity_ids),
            ):
                eid = vrow["entity_id"]
                vuid = vrow["version_uid"]
                vuri = artifact_objects.address(store_uuid, eid, vuid, None)
                aid = eid[9:]
                versions_by_entity[eid].append({
                    "version": vrow["version"],
                    "version_uid": vuid,
                    "parent_uid": vrow["parent_uid"],
                    "version_uri": vuri,
                    "short_uri": _existing_short_uri(conn, vuri),
                    "project_id": vrow["project_id"],
                    "entry_path": vrow["entry_path"],
                    "commit_oid": vrow["commit_oid"],
                    "created_at": vrow["created_at"],
                    "matched_in_scope": vuri in matched_uris_by_card.get(aid, ()),
                    "tasks": [],
                    "outgoing": [],
                    "incoming": [],
                    "files": [],
                })
                all_version_keys.append((eid, vuid))

            vmap = {(eid, v["version_uid"]): v for eid, vlist in versions_by_entity.items() for v in vlist}

            # Active task links per version (scoped to project if project filter is active)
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

            # Files per version (bounded by MAX_TREE_FILES)
            files_count = 0
            files_truncated = False
            for frow in conn.execute(
                f"""SELECT f.entity_id, f.version_uid, f.path, f.mime, f.sha256, b.size_bytes
                    FROM artifact_files f JOIN artifact_blobs b ON b.sha256 = f.sha256
                    WHERE f.entity_id IN ({marks})
                    ORDER BY f.entity_id, f.version_uid, f.path""",
                tuple(entity_ids),
            ):
                target_v = vmap.get((frow["entity_id"], frow["version_uid"]))
                if target_v is None:
                    continue
                if files_count >= MAX_TREE_FILES:
                    files_truncated = True
                    break
                files_count += 1
                target_v["files"].append({
                    "path": frow["path"],
                    "size_bytes": frow["size_bytes"],
                    "mime": frow["mime"],
                    "sha256": frow["sha256"],
                    "file_uri": artifact_objects.address(store_uuid, frow["entity_id"], frow["version_uid"], frow["path"]),
                })

            # Provenance links (outgoing & incoming) across versions
            for lrow in conn.execute(
                f"""SELECT l.src_id, l.src_version_uid, l.src_path,
                           l.dst_id, l.dst_version_uid, l.dst_path,
                           de.title AS dst_title, dv.version AS dst_ver
                    FROM artifact_file_links l
                    JOIN entities de ON de.id = l.dst_id
                    JOIN artifact_versions dv ON dv.entity_id = l.dst_id AND dv.version_uid = l.dst_version_uid
                    WHERE l.src_id IN ({marks})""",
                tuple(entity_ids),
            ):
                src_v = vmap.get((lrow["src_id"], lrow["src_version_uid"]))
                if src_v is None:
                    continue
                ext = visible_entities is not None and lrow["dst_id"] not in visible_entities
                src_v["outgoing"].append({
                    "src_path": lrow["src_path"],
                    "target_uri": artifact_objects.address(store_uuid, lrow["dst_id"], lrow["dst_version_uid"], lrow["dst_path"]),
                    "external_project": ext,
                    "artifact_id": None if ext else lrow["dst_id"][9:],
                    "card_title": None if ext else lrow["dst_title"],
                    "version": None if ext else lrow["dst_ver"],
                    "path": None if ext else lrow["dst_path"],
                })

            for lrow in conn.execute(
                f"""SELECT l.src_id, l.src_version_uid, l.src_path,
                           l.dst_id, l.dst_version_uid, l.dst_path,
                           se.title AS src_title, sv.version AS src_ver
                    FROM artifact_file_links l
                    JOIN entities se ON se.id = l.src_id
                    JOIN artifact_versions sv ON sv.entity_id = l.src_id AND sv.version_uid = l.src_version_uid
                    WHERE l.dst_id IN ({marks}) AND sv.closed = 1""",
                tuple(entity_ids),
            ):
                dst_v = vmap.get((lrow["dst_id"], lrow["dst_version_uid"]))
                if dst_v is None:
                    continue
                if visible_entities is not None and lrow["src_id"] not in visible_entities:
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
        # A card has active forks if it has multiple versions and an older version is still used by a task or incoming file link
        older_active = any(
            bool(v["tasks"]) or bool(v["incoming"]) or v["matched_in_scope"]
            for v in vlist[:-1]
        )
        cards_out.append({
            **meta,
            "latest_version": latest_v["version"],
            "latest_version_uri": latest_v["version_uri"],
            "version_count": len(vlist),
            "has_forks": len(vlist) > 1 and older_active,
            "versions": vlist,
        })

    return {
        "status": "ok",
        "cards": cards_out,
        "truncated": truncated,
        "files_truncated": files_truncated,
    }


def _require_settings(settings):
    if settings is None:
        raise ArtifactError("unavailable", "Операции хранилища артефактов требуют привязанной конфигурации workspace")


def handle_get(handler, url, *, settings, database, workspace, store_args, api):
    editing = handler.edit_key()
    if editing is None:
        return
    if settings is not None and not handler.notification_database_matches():
        handler.send_data(409, {"error": "Откройте карту заново для актуальной базы workspace", "code": "store_changed"})
        return
    try:
        path = url.path
        if path == "/api/storage/overview":
            params = _parse_query(url.query, {"deep"}, bools=("deep",))
            payload = _read_overview(settings, database, workspace, store_args, editing, params.get("deep", False), api)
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
                    with closing(api.connect_workspace(database, readonly=True)) as conn:
                        with api.transaction(conn, write=False):
                            schema = conn.execute("PRAGMA user_version").fetchone()[0]
                            if schema == 0 or schema > api.SCHEMA:
                                handler.send_data(200, empty_tasks)
                                return
                            api.backend(conn)
                            rows, totals = _query_tasks(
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
                    handler.send_data(200, empty_tasks)
                    return
                raise
            except api.MemoryError:
                handler.send_data(200, empty_tasks)
                return
            handler.send_data(200, {"status": "ok", "tasks": rows, "totals": totals})
            return
        _require_settings(settings)
        with _workspace_lock(settings, database):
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
                    tag=_optional_str(params.get("tag"), "tag", max_len=200),
                    general=params.get("general", False),
                    id=_optional_str(params.get("id"), "id", max_len=200),
                    all_versions=params.get("all_versions", False),
                    count=params.get("count", False),
                    after=_optional_str(params.get("after"), "after", max_len=512),
                    limit=limit,
                )
                payload = artifact_commands.run(settings, args, api)
                if not args.count:
                    payload = _enrich_list_payload(settings, payload, api)
                handler.send_data(200, payload)
                return
            if path == "/api/artifacts/suggest":
                params = _parse_query(
                    url.query,
                    {"prefix", "project", "task", "role", "type", "tag", "general", "limit"},
                    ints=("limit",),
                    bools=("general",),
                )
                prefix = _required_str(params.get("prefix"), "prefix", max_len=200)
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
                    tag=_optional_str(params.get("tag"), "tag", max_len=200),
                    general=params.get("general", False),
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
                uri = _required_str(params.get("uri"), "uri", max_len=2048)
                section = _optional_str(params.get("section"), "section", max_len=32)
                if section not in (None, "files", "versions", "tasks", "task-history", "outgoing", "incoming"):
                    raise ArtifactError("invalid_request", "Unsupported artifact section")
                args = _command_args(
                    "show",
                    uri=uri,
                    section=section,
                    project=_optional_str(params.get("project"), "project", max_len=200),
                    after=_optional_str(params.get("after"), "after", max_len=512),
                    limit=_bounded_int(params.get("limit", 100), 1, 200, "limit"),
                )
                payload = _enrich_show_payload(settings, artifact_commands.run(settings, args, api), api)
                handler.send_data(200, payload)
                return
            if path == "/api/artifacts/diff":
                params = _parse_query(
                    url.query,
                    {"before", "after_version", "project", "after", "limit"},
                    ints=("limit",),
                )
                args = _command_args(
                    "diff",
                    before=_required_str(params.get("before"), "before", max_len=2048),
                    after_version=_required_str(params.get("after_version"), "after_version", max_len=2048),
                    project=_optional_str(params.get("project"), "project", max_len=200),
                    after=_optional_str(params.get("after"), "after", max_len=512),
                    limit=_bounded_int(params.get("limit", 100), 1, 200, "limit"),
                )
                payload = _enrich_diff_payload(settings, artifact_commands.run(settings, args, api), api)
                handler.send_data(200, payload)
                return
            if path == "/api/artifacts/content":
                params = _parse_query(url.query, {"uri", "project", "max_bytes"}, ints=("max_bytes",))
                args = _command_args(
                    "cat",
                    uri=_required_str(params.get("uri"), "uri", max_len=2048),
                    project=_optional_str(params.get("project"), "project", max_len=200),
                    max_bytes=_bounded_int(params.get("max_bytes", 65536), 1, 65536, "max_bytes"),
                    max_chars=96000,
                )
                if args.project is not None:
                    # Ensure project visibility is checked before reading bytes when project is supplied.
                    show_args = _command_args("show", uri=args.uri, project=args.project)
                    artifact_commands.run(settings, show_args, api)
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/artifacts/download":
                params = _parse_query(url.query, {"uri", "project"})
                uri = _required_str(params.get("uri"), "uri", max_len=2048)
                project = _optional_str(params.get("project"), "project", max_len=200)
                filename, content_type, data = _build_download(settings, uri, project, store_args, api)
                handler.send_data(200, data, content_type, (("Content-Disposition", _content_disposition(filename)),))
                return
    except (ArtifactError, MemoryError, sqlite3.Error, OSError) as exc:
        status, payload = _error_response(exc)
        handler.send_data(status, payload)


def _string_list(value, field, max_items=50):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max_items:
        raise ArtifactError("invalid_request", f"{field} must be a list of at most {max_items} strings")
    return [_required_str(item, field, max_len=200) for item in value]


def handle_post(handler, path, body, *, settings, database, write_lock, api):
    if not isinstance(body, dict):
        handler.send_data(400, {"error": "Expected a JSON object", "code": "invalid_request"})
        return
    if settings is not None and not handler.notification_database_matches():
        handler.send_data(409, {"error": "Откройте карту заново для актуальной базы workspace", "code": "store_changed"})
        return
    if not write_lock.acquire(timeout=10):
        handler.send_data(503, {"error": "Другая операция хранилища ещё выполняется; повторите запрос", "code": "busy"})
        return
    try:
        if not handler.require_edit_key():
            return
        with _workspace_lock(settings, database):
            if path == "/api/storage/optimize":
                apply_changes = body.get("apply", False)
                if type(apply_changes) is not bool:
                    raise ArtifactError("invalid_request", "apply must be a boolean")
                if settings is not None:
                    artifact_workspace.check_pending(settings)
                opt_args = SimpleNamespace(action="optimize", apply=apply_changes, max_chars=16000, project_path=None)
                with closing(api.connect_workspace(database, readonly=not apply_changes)) as conn:
                    handler.send_data(200, storage.run(conn, opt_args, api, database))
                return
            _require_settings(settings)
            if path == "/api/artifacts/tag":
                add_tags = _string_list(body.get("add"), "add")
                remove_tags = _string_list(body.get("remove"), "remove")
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
                    target=_required_str(body.get("target"), "target", max_len=2048),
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
                    uri=_required_str(body.get("uri"), "uri", max_len=2048),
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
                    uri=_required_str(body.get("uri"), "uri", max_len=2048),
                    project=_optional_str(body.get("project"), "project", max_len=200),
                )
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/storage/verify":
                args = _command_args(
                    "verify",
                    uri=_optional_str(body.get("uri"), "uri", max_len=2048),
                    project=_optional_str(body.get("project"), "project", max_len=200),
                )
                if args.uri is not None and args.project is not None:
                    # Enforce project visibility before reading bytes when scoped.
                    artifact_commands.run(settings, _command_args("show", uri=args.uri, project=args.project), api)
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
            if path == "/api/storage/repack":
                raw = body.get("raw", False)
                if type(raw) is not bool:
                    raise ArtifactError("invalid_request", "raw must be a boolean")
                args = _command_args("repack", raw=raw)
                handler.send_data(200, artifact_commands.run(settings, args, api))
                return
    except (ArtifactError, MemoryError, sqlite3.Error, OSError) as exc:
        status, payload = _error_response(exc)
        handler.send_data(status, payload)
    finally:
        write_lock.release()
