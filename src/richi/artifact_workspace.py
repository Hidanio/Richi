"""Independent workspace identity and operation locks for the file catalog."""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import uuid

from richi_launcher.config import _platform_dirs, resolve_settings
from . import private_files
from .memory import MemoryError


class ArtifactError(MemoryError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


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
    from .artifact_objects import valid_uuid

    if any(not valid_uuid(record["uuid"]) for record in records.values()):
        raise ArtifactError("workspace_mismatch", "Invalid independent store UUID")
    return records


def key_for(settings):
    if settings.workspace:
        canonical = resolve_settings(workspace=settings.workspace, environ={})
    else:
        canonical = resolve_settings(config_file=str(settings.config_file), config_required=False, environ={})
    if canonical.database == settings.database:
        return "config:" + str(settings.config_file)
    return "database:" + str(settings.database)


def entry(settings, records):
    key = key_for(settings)
    by_path = [k for k, v in records.items() if v["database"] == str(settings.database)]
    if by_path and by_path != [key]:
        # A database first opened by an explicit path may subsequently become
        # the configured default. Both selectors still name its original store.
        database_key = "database:" + str(settings.database)
        if len(by_path) != 1 or key in records or database_key not in (key, by_path[0]):
            raise ArtifactError("workspace_mismatch", "Conflicting artifact registrations")
        key = by_path[0]
    record = records.get(key)
    if record and (
        record["database"] != str(settings.database) or record["data_dir"] != str(settings.data_dir)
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
    digest = hashlib.sha256(os.fsencode(settings.database)).hexdigest()
    return registry_path().parent / ("artifact-" + digest + ".lock")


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
        if any(v["database"] == str(settings.database) for v in registry().values()):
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


def _discard_uncommitted_reservation(conn, path, key, reservation):
    # A schema commit can succeed even when its caller receives an exception.
    # In that case the saved UUID is needed to finish activation on a retry.
    if conn.in_transaction:
        return
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1, 2, 3) or (version and metadata(conn, "artifact_store_uuid") is not None):
        return
    with private_files.locked(path):
        records = registry()
        if records.get(key) == reservation:
            del records[key]
            persist(records)


def provision(settings, conn, action, api):
    """Reserve before the schema commit, then activate the same identity."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in {0, 1, 2, 3, 4}:
        raise ArtifactError("migration_required", "Cannot migrate unknown schema version: " + str(version))
    if action == "init":
        api.check_initializable(conn)
    stored = metadata(conn, "artifact_store_uuid") if version else None
    restoring_legacy = action == "migrate" and 1 <= version <= 3 and stored is None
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
                _discard_uncommitted_reservation(conn, path, key, reservation)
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
