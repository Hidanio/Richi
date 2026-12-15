"""Independent workspace identity and operation locks for the file catalog."""

import contextlib
import ctypes
from dataclasses import is_dataclass, replace
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from types import SimpleNamespace
import time
import uuid

from richi_launcher.config import ConfigError, _platform_dirs
from richi_launcher.workspaces import _status, choose_config
from . import artifact_catalog, private_files
from .artifact_paths import directory_case, folded_spelling, listed_linux_alias, location_identity, observed_case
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


def _casefold_volume(path):
    if sys.platform != "darwin":
        return None
    # Darwin exposes _PC_CASE_SENSITIVE as 11 in sys/unistd.h.
    for parent in path.parents:
        try:
            if os.pathconf(parent, 11) != 0:
                return None
            device = parent.stat().st_dev
        except (FileNotFoundError, NotADirectoryError):
            continue
        # Use the same boundary before and after init creates intermediate
        # directories (e.g. Library/Application Support/Richi/workspaces).
        while parent != parent.parent and parent.parent.stat().st_dev == device:
            parent = parent.parent
        return parent
    return None


def _fold_from(path, parent):
    return parent / folded_spelling(str(path.relative_to(parent)))


def _matches_location(candidate, selected, identity, record=None):
    if candidate == selected:
        return True
    try:
        other = location_identity(candidate)
    except OSError:
        # A detached or unreadable volume belonging to another workspace does
        # not prevent a lookup at the selected path, which was probed first.
        return False
    if other == identity:
        return True
    if sys.platform != "linux":
        return False
    if other[2] == identity[2] == "":
        try:
            return listed_linux_alias(candidate, selected)
        except OSError:
            # An ambiguous lookup must not open the unregistered stale inode.
            return None
    if (other[:2] == identity[:2] and "/" in identity[2]
            and folded_spelling(other[2]) == folded_spelling(identity[2])):
        # A missing intermediate directory can have its own lookup rules.
        # Require the saved path before init can create anything at an alias.
        return None
    if folded_spelling(candidate.name) != folded_spelling(selected.name):
        return False
    # A Linux case-insensitive mount can still cache the old inode under an
    # alternate name after the registered spelling has disappeared.
    if candidate.name == selected.name:
        return False
    try:
        if not candidate.parent.samefile(selected.parent):
            return False
        parent = selected.parent.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    comparison = directory_case(selected.parent)
    if comparison is None and record and record.get("case_parent") == [parent.st_dev, parent.st_ino]:
        comparison = record.get("ascii_case")
    if comparison == "sensitive":
        return False
    if (comparison == "insensitive"
            and os.fsencode(candidate.name).lower() == os.fsencode(selected.name).lower()):
        return True
    # Case folding alone cannot identify a missing file on an unknown volume.
    return None


def _same_location(candidate, selected):
    selected = Path(selected)
    return _matches_location(Path(candidate), selected, location_identity(selected))


def database_registration(database, records):
    selected = Path(database)
    identity = location_identity(selected)
    matches = []
    uncertain = False
    for key, record in records.items():
        match = _matches_location(Path(record["database"]), selected, identity, record)
        if match:
            matches.append((key, record))
        elif match is None:
            uncertain = True
    if len(matches) > 1:
        raise ArtifactError("workspace_mismatch", "Conflicting artifact registrations")
    if not matches and uncertain:
        raise ArtifactError("workspace_mismatch", "Cannot establish the identity of this path. "
                            "Use the registered spelling of the workspace database.")
    return matches[0] if matches else (None, None)


def canonical_database(database):
    # A registered spelling also preserves the original SQLite sidecar names.
    _, record = database_registration(database, registry())
    if record:
        return Path(record["database"])
    try:
        info = database.stat()
    except (FileNotFoundError, NotADirectoryError):
        pass
    else:
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise ArtifactError(
                "workspace_mismatch", "The unregistered database has multiple hard links. Close its readers and "
                "writers, preserve any copies with a SQLite backup, and leave the database at one name before retrying."
            )
    return _disk_path(database)


def canonical_settings(settings):
    database = canonical_database(settings.database)
    if is_dataclass(settings):
        return replace(settings, database=database)
    return SimpleNamespace(**{**vars(settings), "database": database})


def key_for(settings):
    # The launcher's workspace listing resolves the configured database without
    # process storage overrides, including on launchers predating environ=.
    workspace = getattr(settings, "workspace", None)
    config_file = getattr(settings, "config_file", None)
    if not workspace and config_file is None:
        return "database:" + str(settings.database)
    path, _, name = choose_config(workspace=workspace,
                                  config_file=None if workspace else config_file)
    configured = _status(name or "default", {"config_file": str(path)})
    if "error" in configured:
        raise ConfigError(configured["error"])
    if _same_location(configured["database"], settings.database):
        return "config:" + str(_disk_path(config_file or path))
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
        not _matches_location(Path(record["database"]), settings.database, location_identity(settings.database), record)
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


def sync_registry_path(directory):
    # Setup, lock creation or an interrupted init can leave a whole visible
    # directory tree here. Sync its names before letting SQLite commit a UUID.
    directory = directory.resolve()
    while True:
        sync_dir(directory)
        # A profile creator cannot have made a name in a non-writable
        # ancestor (e.g. /home, which may allow traversal but not listing).
        if directory.is_mount() or not os.access(directory.parent, os.W_OK):
            return
        directory = directory.parent


def store_root(record):
    return Path(record["data_dir"]) / "artifacts" / "stores" / record["uuid"]


def check_uuid(stored, record):
    if stored != record["uuid"]:
        raise ArtifactError("workspace_mismatch", "Database UUID differs from the selected workspace")


def check_registered_database(path, conn):
    """Flat SQLite copies have no registration. A registered artifact catalog must match its UUID."""
    _, record = database_registration(path, registry())
    if record:
        _registered_artifact_catalog(conn, record)


def _registered_artifact_catalog(conn, record):
    stored = metadata(conn, "artifact_store_uuid")
    if stored is None and 1 <= conn.execute("PRAGMA user_version").fetchone()[0] <= 5:
        # A pre-artifact migration backup can be put back at its original path.
        # The schema-4 artifact draft also predates schema 6, but has a catalog.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name COLLATE NOCASE "
                            "IN ('artifact_catalog','artifact_versions') LIMIT 1").fetchone():
            return False
    check_uuid(stored, record)
    return True


@contextlib.contextmanager
def flat_backup_destination(destination, *, lock=None):
    """Returning SQLite to a registered name shares its lock with full restore and ordinary readers."""
    _, record = database_registration(destination, registry())
    if not record:
        yield destination, None
        return
    settings = SimpleNamespace(
        database=Path(record["database"]),
        data_dir=Path(record["data_dir"]) if record.get("data_dir") else None,
    )
    acquire = (lambda target: operation_lock(target, exclusive=True, create=True)) if lock is None else lock
    with acquire(settings):
        if database_registration(settings.database, registry())[1] != record:
            raise ArtifactError("busy", "Workspace registration changed; retry the recovery")
        check_pending(settings)
        yield settings.database, record


def renew_recovered_generation(conn, record):
    """The staged catalog keeps its store UUID and its original correction receipts."""
    if _registered_artifact_catalog(conn, record):
        if not valid_uuid(metadata(conn, "artifact_generation")):
            raise ArtifactError("workspace_mismatch", "The recovered catalog lacks a valid artifact generation")
        generation = str(uuid.uuid4())
        with conn:
            conn.execute("UPDATE metadata SET value=? WHERE key='artifact_generation'", (generation,))
            if metadata(conn, "artifact_generation") != generation:
                raise ArtifactError("restore_conflict", "Could not renew the recovered artifact generation")


def registration(settings, conn=None):
    _, record = entry(settings, registry())
    if not record:
        raise ArtifactError(
            "registration_required", "Restore the saved independent registration for this store and its artifact "
            "bundle; see 'richi help artifact restore'."
        )
    if record["state"] != "active":
        raise ArtifactError(
            "registration_required", "Run explicit init or migrate to register this artifact store"
        )
    if conn is not None:
        check_uuid(metadata(conn, "artifact_store_uuid"), record)
    return record


def _lock_for(identity):
    digest = hashlib.sha256(os.fsencode(identity)).hexdigest()
    return registry_path().parent / ("artifact-" + digest + ".lock")


def _named_guard(settings):
    database = canonical_database(settings.database)

    def established(path):
        return path.exists() or path.with_suffix(".restore.json").exists()

    previous = _lock_for(database)
    # Keep guards and restore journals created before case aliases shared a key.
    if established(previous):
        return previous
    canonical = _disk_path(database)
    volume = _casefold_volume(canonical)
    if volume is None:
        return previous
    stable = _lock_for(_fold_from(canonical, volume))
    if not established(stable):
        # Earlier builds folded the suffix below the deepest existing parent at
        # first init. Keep its guard even if more directories now exist or were lost.
        for parent in canonical.parents:
            if parent == volume:
                break
            legacy = _lock_for(_fold_from(canonical, parent))
            if established(legacy):
                return legacy
    return stable


def _inode_guard(database):
    try:
        info = database.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISREG(info.st_mode):
        return _lock_for("inode:{0}:{1}".format(info.st_dev, info.st_ino))
    return None


def _legacy_inode_guard(settings):
    if sys.platform == "linux" and not database_registration(settings.database, registry())[1]:
        return _inode_guard(settings.database)
    return None


def guard_path(settings):
    return _legacy_inode_guard(settings) or _named_guard(settings)


def guard_paths(settings):
    """All workspace guard lock paths associated with SETTINGS."""
    return frozenset(filter(None, (_legacy_inode_guard(settings), _named_guard(settings))))


@contextlib.contextmanager
def operation_lock(settings, *, exclusive=False, create=False, inventory=False, wait=0.0):
    legacy = None if inventory else _legacy_inode_guard(settings)
    named = _named_guard(settings)
    with contextlib.ExitStack() as locks:
        if legacy:
            # Until registration, aliases of an existing file share its inode.
            # Provisioning holds both guards through activation. Older processes
            # may already hold a named guard under the selected spelling.
            locks.enter_context(_locked(settings, legacy, exclusive=exclusive, create=True, wait=wait))
        if not legacy or create or named.exists():
            path = named.with_suffix(".inventory.lock") if inventory else named
            locks.enter_context(_locked(settings, path, exclusive=exclusive, create=create, wait=wait))
        if legacy and _named_guard(settings) != named:
            raise ArtifactError("busy", "Workspace registration changed; retry the operation")
        yield named, legacy


@contextlib.contextmanager
def initialization_lock(settings, held_guards):
    """A first init acquires the common inode guard as soon as SQLite creates the file."""
    if sys.platform != "linux":
        yield
        return
    named, held_inode = held_guards
    inode = _inode_guard(settings.database)
    if inode is None:
        raise ArtifactError("workspace_mismatch", "The database file disappeared during initialization")
    guard = contextlib.nullcontext() if inode == held_inode else _locked(settings, inode, exclusive=True, create=True)
    with guard:
        if _named_guard(settings) != named:
            raise ArtifactError("busy", "Workspace registration changed; retry initialization")
        yield


@contextlib.contextmanager
def _locked(settings, path, *, exclusive, create, wait=0.0):
    flags = (os.O_RDWR if create else os.O_RDONLY) | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            # A copied registration needs explicit provisioning or restore.
            _, record = database_registration(settings.database, registry())
            if record and os.path.lexists(settings.database):
                raise ArtifactError(
                    "busy", "The registered store is waiting for its operation lock", complete=False
                )
            if not os.path.lexists(settings.database):
                raise ArtifactError("not_found", "Database does not exist; run init first: " + str(settings.database))
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = private_files.open_lock(path, flags)
    try:
        deadline = time.monotonic() + max(0.0, float(wait))
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise ArtifactError("busy", "The artifact workspace is busy", complete=False) from exc
                time.sleep(min(0.025, max(0.001, deadline - time.monotonic())))
        yield
    finally:
        os.close(fd)


ARTIFACT_MIN_SCHEMA = 6


def _has_artifact_tables(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name COLLATE NOCASE IN ('artifact_catalog','artifact_versions') LIMIT 1"
    ).fetchone())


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
    has_artifact_catalog = version >= ARTIFACT_MIN_SCHEMA or (version == 4 and _has_artifact_tables(conn))
    if has_artifact_catalog and not stored:
        raise ArtifactError("workspace_mismatch", "The current database has no artifact store UUID")
    restoring_legacy = action == "migrate" and 0 < version < ARTIFACT_MIN_SCHEMA and not has_artifact_catalog and stored is None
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
                if sys.platform == "linux":
                    comparison = observed_case(settings.database)
                    if comparison is not None:
                        parent = settings.database.parent.stat()
                        record.update(ascii_case=comparison, case_parent=[parent.st_dev, parent.st_ino])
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
            sync_registry_path(path.parent)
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
                _discard_uncommitted_reservation(conn, path, key, reservation, ARTIFACT_MIN_SCHEMA)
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


def _legacy_links_sql(conn, api):
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='view' "
                       "AND name='graph_links' COLLATE NOCASE").fetchone()
    if row is None:
        raise api.MemoryError("Cannot install artifact links: the graph_links view is missing")
    api.graph.require_link_view(conn, "graph_links", api)
    # SQLite stores a normalized CREATE VIEW prefix but preserves the identifier's
    # spelling and quoting. Keep the optional column list and the entire query.
    identifier = r"""(?:graph_links|"graph_links"|'graph_links'|`graph_links`|\[graph_links\])"""
    definition, replaced = re.subn("^CREATE VIEW " + identifier, "CREATE VIEW artifact_legacy_links",
                                   row[0], count=1, flags=re.IGNORECASE | re.ASCII)
    if not replaced:
        raise api.MemoryError("Cannot install artifact links: unrecognized graph_links view definition")
    return definition


def has_task_generations(conn):
    return conn.execute(
        "SELECT 1 FROM pragma_table_info('artifact_task_events') WHERE name='request_generation'"
    ).fetchone() is not None


def install_task_generations(conn, api):
    api.execute_script(conn, (api.BASE / "artifact_task_generations.sql").read_text(encoding="utf-8"))


def install_task_events(conn, api, *, draft=False):
    api.execute_script(conn, (api.BASE / "artifact_task_events.sql").read_text(encoding="utf-8"))
    if not draft:
        install_task_generations(conn, api)
    conn.execute("CREATE VIEW artifact_active_tasks AS " + artifact_catalog.active_tasks_sql())
    conn.execute("CREATE VIEW artifact_projected_links AS " + api.graph.artifact_projection_sql())


def install_schema(conn, api, store_uuid=None):
    legacy = _legacy_links_sql(conn, api)
    api.execute_script(conn, (api.BASE / "artifact_schema.sql").read_text(encoding="utf-8"))
    conn.execute(api.graph.artifact_close_sql())
    install_task_events(conn, api)
    conn.execute("INSERT INTO metadata VALUES ('artifact_store_uuid', ?)", (store_uuid or str(uuid.uuid4()),))
    conn.execute("INSERT INTO metadata VALUES ('artifact_generation', ?)", (str(uuid.uuid4()),))
    # DROP VIEW removes its INSTEAD OF triggers, including those installed by the owner.
    triggers = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' "
                            "AND tbl_name='graph_links' COLLATE NOCASE ORDER BY rowid").fetchall()
    conn.execute("DROP VIEW graph_links")
    conn.execute(legacy)
    conn.execute("""CREATE VIEW graph_links AS
        SELECT * FROM artifact_legacy_links UNION ALL
        SELECT id,id,from_ref,to_ref,kind,knowledge_state,origin FROM artifact_projected_links""")
    for (definition,) in triggers:
        conn.execute(definition)


def journal_path(settings):
    return _named_guard(settings).with_suffix(".restore.json")


def sync_restore_journal(path, attempt):
    try:
        sync_dir(path.parent)
    except OSError as exc:
        raise ArtifactError("io_error", "Cannot sync the restore journal directory: " + str(exc),
                            attempt_uuid=attempt["attempt_uuid"], phase=attempt["phase"]) from exc


def check_pending(settings):
    path = journal_path(settings)
    try:
        attempt = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    if attempt["phase"] == "pending":
        raise ArtifactError(
            "busy", "A restore is pending", attempt_uuid=attempt["attempt_uuid"], phase=attempt["phase"]
        )
    if attempt["phase"] == "done" and attempt.get("completion_synced") is not True:
        # A visible replacement may have failed its sync. Older journals
        # also carry no proof of that barrier. Ordinary reads never rewrite it.
        sync_restore_journal(path, attempt)
