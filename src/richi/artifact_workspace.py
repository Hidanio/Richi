"""Independent workspace identity and operation locks for the file catalog."""

import contextlib
import ctypes
from dataclasses import replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import unicodedata
import uuid

from richi_launcher.config import _platform_dirs, resolve_settings
from . import private_files
from .errors import ArtifactError
from .artifact_format import valid_uuid


def metadata(conn, name):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (name,)).fetchone()
    return row[0] if row else None


def registry_path():
    return _platform_dirs()[0] / "artifact-stores.json"


def registry():
    try:
        records = json.loads(registry_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (UnicodeError, ValueError) as exc:
        raise ArtifactError("workspace_mismatch", "Cannot read the independent store registry") from exc
    if not isinstance(records, dict) or any(
        not isinstance(record, dict)
        or not all(isinstance(record.get(k), str) for k in ("uuid", "data_dir", "database"))
        or record.get("state") not in ("pending", "active")
        for record in records.values()
    ):
        raise ArtifactError("workspace_mismatch", "Invalid independent store registration")
    if any(not valid_uuid(record["uuid"]) for record in records.values()):
        raise ArtifactError("workspace_mismatch", "Invalid independent store UUID")
    return records


def _disk_path(path):
    """Darwin realpath returns the volume's preserved spelling, even for an alias."""
    if sys.platform != "darwin":
        return path
    libc = ctypes.CDLL(None, use_errno=True)
    realpath = libc.realpath
    realpath.argtypes = (ctypes.c_char_p, ctypes.c_char_p)
    realpath.restype = ctypes.c_char_p
    # Darwin's realpath(3) writes at most PATH_MAX bytes, including NUL.
    buffer = ctypes.create_string_buffer(1024)
    for ancestor in (path, *path.parents):
        if realpath(os.fsencode(ancestor), buffer):
            return Path(os.fsdecode(buffer.value)) / path.relative_to(ancestor)
    return path


def _lock_identity(path):
    if sys.platform != "darwin":
        return path
    # A missing leaf must get the same lock before and after the first init.
    # Darwin exposes _PC_CASE_SENSITIVE as 11 in sys/unistd.h.
    for parent in path.parents:
        try:
            if os.pathconf(parent, 11) == 0:
                suffix = unicodedata.normalize("NFD", str(path.relative_to(parent))).casefold()
                return _disk_path(parent) / suffix
            break
        except FileNotFoundError:
            continue
    return path


def _same_location(left, right):
    left, right = Path(left), Path(right)
    if left == right:
        return True
    try:
        return left.samefile(right)
    except (FileNotFoundError, NotADirectoryError):
        # A restore can address a registered location after its file is lost.
        if sys.platform != "darwin" or left.name == "" or right.name == "":
            return False
    return _lock_identity(left) == _lock_identity(right)


def database_registration(database, records):
    matches = [(k, v) for k, v in records.items() if _same_location(v["database"], database)]
    if len(matches) > 1:
        raise ArtifactError("workspace_mismatch", "Conflicting artifact registrations")
    return matches[0] if matches else (None, None)


def canonical_settings(settings):
    # A registered spelling also preserves the original SQLite sidecar names.
    _, record = database_registration(settings.database, registry())
    database = Path(record["database"]) if record else _disk_path(settings.database)
    return replace(settings, database=database)


def key_for(settings):
    if settings.workspace:
        canonical = resolve_settings(workspace=settings.workspace, environ={})
    else:
        canonical = resolve_settings(config_file=str(settings.config_file), config_required=False, environ={})
    if _same_location(canonical.database, settings.database):
        return "config:" + str(_disk_path(settings.config_file))
    return "database:" + str(settings.database)


def entry(settings, records):
    key = key_for(settings)
    stored_key, record = database_registration(settings.database, records)
    if record and stored_key != key:
        if key in records or (stored_key.startswith("config:") and key.startswith("config:")
                              and not _same_location(stored_key[7:], key[7:])):
            raise ArtifactError("workspace_mismatch", "Conflicting artifact registrations")
        key = stored_key
    record = records.get(key)
    if record and (
        not _same_location(record["database"], settings.database)
        or not _same_location(record["data_dir"], settings.data_dir)
    ):
        raise ArtifactError(
            "workspace_mismatch", "Database or artifact directory differs from its registration"
        )
    if record and any(k != key and v["uuid"] == record["uuid"] for k, v in records.items()):
        raise ArtifactError("workspace_mismatch", "A store UUID has multiple independent registrations")
    return key, record


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def persist(records):
    private_files.replace(registry_path(), json.dumps(records, sort_keys=True))
    sync_dir(registry_path().parent)


def store_root(record):
    return Path(record["data_dir"]) / "artifacts" / "stores" / record["uuid"]


def registration(settings, conn=None):
    _, record = entry(settings, registry())
    if not record or record["state"] != "active":
        raise ArtifactError(
            "registration_required", "Run explicit init or migrate to register this artifact store"
        )
    if conn is not None and metadata(conn, "artifact_store_uuid") != record["uuid"]:
        raise ArtifactError("workspace_mismatch", "Database UUID differs from the selected workspace")
    return record


def guard_path(settings):
    _, record = database_registration(settings.database, registry())
    database = Path(record["database"]) if record else _disk_path(settings.database)
    def lock_for(identity):
        digest = hashlib.sha256(os.fsencode(identity)).hexdigest()
        return registry_path().parent / ("artifact-" + digest + ".lock")

    previous = lock_for(database)
    # Keep guards and restore journals created before case aliases shared a key.
    if previous.exists() or previous.with_suffix(".restore.json").exists():
        return previous
    return lock_for(_lock_identity(database))


@contextlib.contextmanager
def operation_lock(settings, *, exclusive=False, create=False, inventory=False):
    path = guard_path(settings)
    if inventory:
        path = path.with_suffix(".inventory.lock")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        # A copied registration needs explicit provisioning or restore.
        _, record = database_registration(settings.database, registry())
        if record and os.path.lexists(settings.database):
            raise ArtifactError(
                "busy", "The registered store is waiting for its operation lock", complete=False
            )
        if not os.path.lexists(settings.database):
            raise ArtifactError("not_found", "Database does not exist; run init first: " + str(settings.database))
        # A reader of an existing legacy database can outlive its first
        # migration. The migrator must contend on the same persistent inode.
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ArtifactError("busy", "The artifact workspace is busy", complete=False) from exc
        yield
    finally:
        os.close(fd)


def _discard_uncommitted_reservation(conn, path, key, reservation, target_schema):
    # A schema commit can succeed even when its caller receives an exception.
    # In that case the saved UUID is needed to finish activation on a retry.
    if conn.in_transaction:
        return
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in range(target_schema) or (version and metadata(conn, "artifact_store_uuid") is not None):
        return
    with private_files.locked(path):
        records = registry()
        if records.get(key) == reservation:
            del records[key]
            persist(records)


def provision(settings, conn, action, api):
    """Reserve before the schema commit, then activate the same identity."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != 0 and version not in api.SUPPORTED_VERSIONS:
        raise ArtifactError("migration_required", "Cannot migrate unknown schema version: " + str(version))
    if action == "init":
        api.check_initializable(conn)
    stored = metadata(conn, "artifact_store_uuid") if version else None
    restoring_legacy = action == "migrate" and 0 < version < api.SCHEMA and stored is None
    if version == api.SCHEMA and not stored:
        raise ArtifactError("workspace_mismatch", "The current database has no artifact store UUID")
    stat = settings.database.stat()
    identity = [stat.st_dev, stat.st_ino]
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    reservation = None
    try:
        with private_files.locked(path):
            records = registry()
            key, record = entry(settings, records)
            if not record:
                if stored:
                    raise ArtifactError(
                        "workspace_mismatch", "An imported database cannot establish its own registration"
                    )
                record = dict(
                    uuid=str(uuid.uuid4()),
                    database=str(settings.database),
                    data_dir=str(settings.data_dir),
                    state="pending",
                    identity=identity,
                )
                reservation = record
                records[key] = record
                persist(records)
            elif (
                not (record["state"] == "active" and restoring_legacy)
                and stored != record["uuid"]
                and (record["state"] == "active" or record["identity"] != identity or stored)
            ):
                if record["state"] == "pending" and restoring_legacy and record["identity"] != identity:
                    raise ArtifactError(
                        "workspace_mismatch",
                        "The pending migration reserved a different database file. Retry with the original "
                        "database or run 'richi help artifact restore' and open the local guide, "
                        "section 'Recovering an interrupted first migration from a replacement file'.",
                    )
                raise ArtifactError("workspace_mismatch", "Database differs from its original registration")
            elif record["state"] == "pending":
                # A retry owns the same validated reservation after a crash.
                reservation = record
        # The caller retains the per-database exclusive lock. A different
        # workspace can reserve/activate while this one makes its SQLite backup.
        if action == "init":
            result = api.initialize(conn, settings.database, store_uuid=record["uuid"])
        else:
            result = api.graph.migrate(conn, settings.database, api, store_uuid=record["uuid"])
    except BaseException:
        if reservation is not None:
            # Keep the provisioning error if the store or registry is unreadable.
            with contextlib.suppress(Exception):
                _discard_uncommitted_reservation(conn, path, key, reservation, api.SCHEMA)
        raise
    with operation_lock(settings, create=True, inventory=True):
        pass
    if record["state"] != "active":
        with private_files.locked(path):
            records = registry()
            key, latest = entry(settings, records)
            if latest != record:
                raise ArtifactError("workspace_mismatch", "Artifact registration changed before activation")
            record["state"] = "active"
            records[key] = record
            persist(records)
    return result


def install_schema(conn, api, store_uuid=None):
    api.execute_script(conn, (api.BASE / "artifact_schema.sql").read_text(encoding="utf-8"))
    conn.execute("CREATE VIEW artifact_projected_links AS " + api.graph.artifact_projection_sql())
    conn.execute("INSERT INTO metadata VALUES ('artifact_store_uuid', ?)", (store_uuid or str(uuid.uuid4()),))
    conn.execute("INSERT INTO metadata VALUES ('artifact_generation', ?)", (str(uuid.uuid4()),))
    legacy = conn.execute("SELECT sql FROM sqlite_master WHERE name='graph_links'").fetchone()[0]
    conn.execute("DROP VIEW graph_links")
    conn.execute(legacy.replace("VIEW graph_links", "VIEW artifact_legacy_links", 1))
    conn.execute("""CREATE VIEW graph_links AS
        SELECT *,NULL AS project_id FROM artifact_legacy_links UNION ALL
        SELECT id,id,from_ref,to_ref,kind,knowledge_state,origin,project_id FROM artifact_projected_links""")


def journal_path(settings):
    return guard_path(settings).with_suffix(".restore.json")


def check_pending(settings):
    try:
        attempt = json.loads(journal_path(settings).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    if attempt["phase"] == "pending":
        raise ArtifactError(
            "busy", "A restore is pending", attempt_uuid=attempt["attempt_uuid"], phase=attempt["phase"]
        )
