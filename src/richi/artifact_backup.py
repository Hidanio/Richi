"""Verified bundle format 1 and cold, create-only workspace restoration."""

import base64
import contextlib
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import uuid

from . import artifact_objects as objects, artifact_workspace as ws, git_evidence, private_files
from .errors import ArtifactCodecUnavailable, ArtifactError, store_busy
from .artifact_format import destination_receipt


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ArtifactError("invalid_bundle", "Duplicate manifest field")
        result[key] = value
    return result


def safe_json(path):
    with objects.regular(path) as file:
        return json.load(file, object_pairs_hook=unique)


def size_digest(path):
    sha = hashlib.sha256()
    size = 0
    with objects.regular(path) as stream:
        for chunk in iter(lambda: stream.read(objects.BUFFER), b""):
            sha.update(chunk)
            size += len(chunk)
    return size, sha.hexdigest()


def sources(conn):
    from . import checkpoints
    yield from checkpoints.sources(conn)
    for table in ("entries", "entities", "graph_edges"):
        for (value,) in conn.execute("SELECT sources FROM " + table):
            yield from json.loads(value)
    for table in ("entry_history", "entity_history", "edge_history"):
        for row in conn.execute("SELECT before_json,after_json FROM " + table):
            for value in row:
                if value:
                    yield from json.loads(value).get("sources", [])


def inventory(conn):
    artifact = {
        r[0]: r[1]
        for r in conn.execute("""SELECT DISTINCT sha256,size_bytes FROM artifact_files
        JOIN artifact_blobs USING(sha256)""")
    }
    snapshots, external = set(), set()
    for source in sources(conn):
        if "git" not in source:
            continue
        git_evidence.validate_anchor(source)
        anchor = source["git"]
        external.add((anchor["repo_id"], anchor["commit"], anchor["path"]))
        if anchor["mode"] == "worktree":
            snapshots.add(source["sha256"])
    return artifact, snapshots, [dict(repo_id=p, commit=c, path=f) for p, c, f in sorted(external)]


def relpath(kind, sha):
    if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{64}", sha):
        raise ArtifactError("invalid_bundle", "Invalid SHA-256")
    if kind == "artifact":
        return "objects/sha256/" + sha[:2] + "/" + sha
    if kind == "git_snapshot":
        return "git/" + sha + ".blob"
    raise ArtifactError("invalid_bundle", "Unknown object class")


def target(settings, record, item):
    if item["kind"] == "artifact":
        return objects.blob_path(ws.store_root(record), item["sha256"])
    return git_evidence.snapshot_directory(settings.database) / (item["sha256"] + ".blob")


def verify_file(path, item, *, in_store=False, sink=None):
    # Format 1 stores canonical bytes for every member, including artifact blobs.
    reader = objects.verified if in_store and item["kind"] == "artifact" else objects.verified_raw
    reader(path, item["sha256"], item["size_bytes"], sink=sink)


def verify_existing(path, item):
    try:
        verify_file(path, item, in_store=True)
    except ArtifactCodecUnavailable:
        raise
    except (OSError, ArtifactError) as exc:
        raise ArtifactError("restore_conflict", "Existing object differs: " + item["path"]) from exc


def copy(src, dst, item, *, from_store=False):
    with objects.directory_fd(dst.parent, create=True) as parent:
        fd = os.open(dst.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as out:
            verify_file(src, item, in_store=from_store, sink=out)
            out.flush()
            os.fsync(out.fileno())
        os.fsync(parent)


@contextlib.contextmanager
def snapshot(path):
    with contextlib.closing(
        sqlite3.connect(path.resolve().as_uri() + "?immutable=1&mode=ro", uri=True)
    ) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA temp_store=MEMORY")
        yield conn


@lru_cache(maxsize=8)
def _required_layout(api, version, backend, task_draft):
    """Derive application tables, columns and trigger owners from the shipped SQL."""
    scripts = ["schema.sql", "graph_schema.sql", "artifact_schema.sql"]
    if version != 4:
        scripts.extend(("tracker_schema.sql", "board_schema.sql"))
    if version >= 8:
        scripts.append("scenario_schema.sql")
    with contextlib.closing(sqlite3.connect(":memory:")) as reference:
        for script in scripts:
            reference.executescript((api.BASE / script).read_text(encoding="utf-8"))
        reference.execute(api.graph.artifact_close_sql())
        journal_layout = []
        if version >= 7:
            ws.install_task_events(reference, api, draft=task_draft)
            # Schema 7 defines these semantics. Column names alone would accept a
            # journal without constraints or a projection that includes revoked facts.
            journal_layout = reference.execute("""SELECT type,name,sql FROM sqlite_master
                WHERE tbl_name='artifact_task_events' OR name IN ('artifact_active_tasks','artifact_projected_links')""").fetchall()
        tables = [row[0] for row in reference.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")]
        if backend == "fts5":
            reference.executescript(api.FTS_SQL)
            # FTS5 owns its shadow tables. Use only its public columns and triggers.
            tables.append("entries_fts")
        columns = {table: tuple(row[1] for row in reference.execute("PRAGMA table_info(" + table + ")"))
                   for table in tables}
        triggers = set(reference.execute("SELECT name,tbl_name FROM sqlite_master WHERE type='trigger'"))
    return columns, triggers, journal_layout


def validate_db(conn, store, api, *, expected_schema=None, layout_error="invalid_bundle", check_contents=True,
                allow_task_draft=True):
    trust = conn.execute("PRAGMA trusted_schema").fetchone()
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        _validate_db(conn, store, api, expected_schema, layout_error, check_contents, allow_task_draft)
    finally:
        if trust and trust[0]:
            conn.execute("PRAGMA trusted_schema=ON")


def _validate_db(conn, store, api, expected_schema, layout_error, check_contents, allow_task_draft):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if expected_schema is not None and version != expected_schema:
        raise ArtifactError("invalid_bundle", "Snapshot schema differs from its manifest")
    if not api.graph.has_artifact_layout(conn, version):
        raise ArtifactError(layout_error, "Snapshot is missing required schema objects or artifact identities")
    try:
        task_draft = allow_task_draft and version == 7 and not ws.has_task_generations(conn)
        columns, triggers, journal_layout = _required_layout(api, version, api.backend(conn), task_draft)
        # Prepare the actual tables and views without scanning rows. Older
        # projections and triggers can use different SQL for the same interface.
        api.graph.require_artifact_views(conn, api)
        for name, expected in columns.items():
            description = conn.execute("SELECT * FROM " + name + " LIMIT 0").description
            actual = tuple(column[0] for column in description)
            if name in api.graph.ARTIFACT_TABLES:
                # The catalog uses positional inserts.
                matches = actual == expected
            else:
                matches = set(expected).issubset(actual)
            if not matches:
                raise api.MemoryError("Unexpected application columns in " + name)
        for kind, name, definition in journal_layout:
            row = conn.execute("SELECT sql FROM sqlite_master WHERE type=? AND name=?", (kind, name)).fetchone()
            if row is None or row[0] != definition:
                raise api.MemoryError("Unexpected definition of " + name)
        installed = {tuple(row) for row in conn.execute(
            "SELECT name,tbl_name FROM sqlite_master WHERE type='trigger'")}
        missing = triggers - installed
        if missing:
            name, table = min(missing)
            raise api.MemoryError("Missing application trigger " + name + " on " + table)
    except api.MemoryError as exc:
        raise ArtifactError(layout_error, "Snapshot workspace schema is unusable: " + str(exc)) from exc
    except sqlite3.OperationalError as exc:
        if not any(reason in str(exc) for reason in ("no such column", "no such table", "no such module")):
            raise
        raise ArtifactError(layout_error, "Snapshot is missing a required table, column or module") from exc
    if ws.metadata(conn, "artifact_store_uuid") != store:
        raise ArtifactError("workspace_mismatch", "Snapshot belongs to another workspace")
    if not check_contents:
        return
    if [r[0] for r in conn.execute("PRAGMA integrity_check")] != ["ok"] or conn.execute(
        "PRAGMA foreign_key_check"
    ).fetchone():
        raise ArtifactError("integrity_error", "Snapshot failed SQLite integrity checks")
    if version >= 7 and conn.execute("""SELECT 1 FROM artifact_task_events
            GROUP BY entity_id,version_uid,project_id,task_id,role HAVING count(*) != max(revision) LIMIT 1""").fetchone():
        raise ArtifactError("integrity_error", "Artifact task history contains a revision gap")
    if conn.execute("SELECT 1 FROM artifact_versions WHERE closed!=1").fetchone():
        raise ArtifactError("integrity_error", "Snapshot contains an unpublished manifest")
    if version >= 7:
        from . import artifact_shortlinks

        artifact_shortlinks.validate_links(conn, store)
    from . import checkpoints
    try:
        checkpoints.validate_store(conn, api)
    except api.MemoryError as exc:
        raise ArtifactError(layout_error, str(exc)) from exc


def backup(settings, conn, record, destination, api, max_chars):
    # The digest length is fixed; SQLite row counts fit in a signed 64-bit integer.
    result = dict(
        status="created",
        path=str(destination),
        bundle_id="0" * 64,
        store_uuid=record["uuid"],
        file_count=2**63 - 1,
    )
    destination_receipt(result, max_chars)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".richi-backup-") as temp:
        bundle = Path(temp) / "bundle"
        bundle.mkdir(mode=0o700)
        database = bundle / "database.sqlite3"
        database.touch(mode=0o600)
        with contextlib.closing(sqlite3.connect(database)) as saved:
            conn.backup(saved)
            if saved.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise ArtifactError("integrity_error", "Snapshot could not be made standalone")
        # Darwin can retain an unused SHM file after switching a private snapshot to DELETE.
        Path(str(database) + "-shm").unlink(missing_ok=True)
        with snapshot(database) as saved:
            saved_schema = saved.execute("PRAGMA user_version").fetchone()[0]
            validate_db(saved, record["uuid"], api, expected_schema=saved_schema, layout_error="integrity_error")
            blobs, git, external = inventory(saved)
        files = []
        for kind, shas in (("artifact", blobs), ("git_snapshot", git)):
            for sha in sorted(shas):
                item = dict(kind=kind, sha256=sha, path=relpath(kind, sha))
                src = target(settings, record, item)
                with objects.object_integrity(sha):
                    if kind == "artifact":
                        item["size_bytes"] = blobs[sha]
                    else:
                        info = src.lstat()
                        if not stat.S_ISREG(info.st_mode):
                            raise ArtifactError("invalid_path", "Expected a regular file")
                        item["size_bytes"] = info.st_size
                    copy(src, bundle / item["path"], item, from_store=True)
                files.append(item)
        size, sha = size_digest(database)
        manifest = dict(
            bundle_format=1,
            database_schema=saved_schema,
            store_uuid=record["uuid"],
            database=dict(path="database.sqlite3", size_bytes=size, sha256=sha),
            files=files,
            external_git=external,
        )
        private_files.replace(
            bundle / "manifest.json",
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        )
        _, bundle_id = size_digest(bundle / "manifest.json")
        ws.sync_dir(bundle)
        objects.publish_directory(bundle, destination)
    return dict(
        status="created",
        path=str(destination),
        bundle_id=bundle_id,
        store_uuid=record["uuid"],
        file_count=len(files),
    )


def validate_manifest(manifest, record, api):
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("bundle_format")) is not int
        or manifest["bundle_format"] != 1
    ):
        raise ArtifactError("unsupported_bundle_format", "Expected artifact bundle format 1")
    if set(manifest) != {
        "bundle_format",
        "database_schema",
        "database",
        "files",
        "store_uuid",
        "external_git",
    }:
        raise ArtifactError("invalid_bundle", "Unexpected manifest fields")
    if manifest["store_uuid"] != record["uuid"]:
        raise ArtifactError("workspace_mismatch", "Bundle belongs to a different registered workspace")
    if type(manifest["database_schema"]) is not int or manifest["database_schema"] not in (4, *range(6, api.SCHEMA + 1)):
        raise ArtifactError("invalid_bundle", "Unsupported database schema")
    db = manifest["database"]
    if (
        not isinstance(db, dict)
        or set(db) != {"path", "size_bytes", "sha256"}
        or db["path"] != "database.sqlite3"
    ):
        raise ArtifactError("invalid_bundle", "Invalid database descriptor")
    if not isinstance(manifest["files"], list) or not isinstance(manifest["external_git"], list):
        raise ArtifactError("invalid_bundle", "Expected files and external_git arrays")
    for dep in manifest["external_git"]:
        if (
            not isinstance(dep, dict)
            or set(dep) != {"repo_id", "commit", "path"}
            or not all(isinstance(v, str) and v for v in dep.values())
            or not git_evidence.OID.fullmatch(dep["commit"])
        ):
            raise ArtifactError("invalid_bundle", "Invalid external Git dependency")
    paths = {"manifest.json", "database.sqlite3"}
    for item in [db] + manifest["files"]:
        if (
            not isinstance(item, dict)
            or type(item.get("size_bytes")) is not int
            or item["size_bytes"] < 0
            or not isinstance(item.get("sha256"), str)
            or not re.fullmatch("[a-f0-9]{64}", item["sha256"])
        ):
            raise ArtifactError("invalid_bundle", "Invalid file descriptor")
        if item is not db:
            if (
                set(item) != {"kind", "sha256", "path", "size_bytes"}
                or item["path"] != relpath(item["kind"], item["sha256"])
                or item["path"] in paths
            ):
                raise ArtifactError("invalid_bundle", "Invalid or duplicate file path")
            paths.add(item["path"])
    return paths


def closure(conn, manifest):
    blobs, git, external = inventory(conn)
    files = manifest["files"]
    if (
        {i["sha256"]: i["size_bytes"] for i in files if i["kind"] == "artifact"} != blobs
        or {i["sha256"] for i in files if i["kind"] == "git_snapshot"} != git
        or sorted(manifest["external_git"], key=lambda e: (e["repo_id"], e["commit"], e["path"])) != external
    ):
        raise ArtifactError("invalid_bundle", "Manifest differs from snapshot reachability")


def journal(settings):
    try:
        return safe_json(ws.journal_path(settings))
    except FileNotFoundError:
        return None


def persist(settings, entry):
    path = ws.journal_path(settings)
    private_files.replace(path, json.dumps(entry, sort_keys=True))
    ws.sync_restore_journal(path, entry)


def sidecars(db):
    return any(os.path.lexists(str(db) + ext) for ext in ("-wal", "-shm", "-journal"))


def marker(conn, entry):
    return (
        ws.metadata(conn, "artifact_restore_attempt") == entry["attempt_uuid"]
        and ws.metadata(conn, "artifact_restore_bundle") == entry["bundle_id"]
    )


def restored_receipt(status, entry, conn, api):
    from . import index_check, storage

    receipt = dict(status=status, bundle_id=entry["bundle_id"], attempt_uuid=entry["attempt_uuid"])
    installed_schema = conn.execute("PRAGMA user_version").fetchone()[0]
    needs_migrate = installed_schema < api.SCHEMA or not api.graph.layout_current(
        conn, api, installed_schema=installed_schema
    )
    fts_drifted = False
    try:
        backend = api.backend(conn)
    except api.MemoryError:
        backend = None
    if backend == "fts5":
        try:
            with storage.sql_deadline(conn, storage.SQL_SECONDS):
                fts_kind, _ = index_check.inspect_fts(conn, backend, api)
            fts_drifted = fts_kind == "drift"
        except sqlite3.DatabaseError as exc:
            if not (isinstance(exc, sqlite3.OperationalError) and index_check.is_interrupt(exc)):
                fts_drifted = False
    if fts_drifted:
        receipt.update(schema_version=installed_schema, next_command="richi storage optimize --apply")
        if needs_migrate:
            receipt["next_commands"] = ["richi storage optimize --apply", "richi migrate"]
    elif needs_migrate:
        # An older runtime may retain a pre-upgrade layout. Finish that exact
        # attempt before offering a separate live migration.
        receipt.update(schema_version=installed_schema, next_command="richi migrate")
    return receipt


def sync_restored_directories(settings, record, files):
    database_dir = settings.database.parent
    data_dir = Path(record["data_dir"])
    parents_by_base = {database_dir: {database_dir}}
    for item in files:
        base = data_dir if item["kind"] == "artifact" else database_dir
        parents_by_base.setdefault(base, set()).add(target(settings, record, item).parent)
    for base, parents in parents_by_base.items():
        objects.sync_object_directories(base, parents)


def finish(settings, entry, record, api, *, installation_synced=False):
    if entry["phase"] == "done":
        confirmed = entry.get("completion_synced") is True
        if not confirmed:
            ws.sync_restore_journal(ws.journal_path(settings), entry)
        with contextlib.closing(api.connect(settings.database, readonly=True)) as conn:
            if not marker(conn, entry) or ws.metadata(conn, "artifact_store_uuid") != record["uuid"]:
                raise ArtifactError("restore_conflict", "Existing database differs from completed restore")
            receipt = restored_receipt("replayed", entry, conn, api)
        if not confirmed:
            persist(settings, dict(entry, completion_synced=True))
        return receipt
    if sidecars(settings.database) or size_digest(settings.database)[1] != entry.get("prepared_sha256"):
        raise ArtifactError("restore_conflict", "Installed database differs from the prepared snapshot")
    raw = base64.b64decode(entry["manifest_b64"], validate=True)
    if hashlib.sha256(raw).hexdigest() != entry["bundle_id"]:
        raise ArtifactError("restore_conflict", "Saved manifest differs from the restore attempt")
    manifest = json.loads(raw, object_pairs_hook=unique)
    validate_manifest(manifest, record, api)
    with snapshot(settings.database) as conn:
        if not marker(conn, entry):
            raise ArtifactError("restore_conflict", "Database has a different restore marker")
        validate_db(conn, record["uuid"], api)
        closure(conn, manifest)
        receipt = restored_receipt("restored", entry, conn, api)
    for item in manifest["files"]:
        try:
            with objects.object_integrity(item["sha256"], missing_ok=True):
                verify_file(target(settings, record, item), item, in_store=True)
        except FileNotFoundError as exc:
            raise ArtifactError(
                "integrity_error",
                "Installed restore object is missing",
                attempt_uuid=entry["attempt_uuid"],
                phase="pending",
            ) from exc
        except ArtifactError as exc:
            if exc.code == "integrity_error":
                raise ArtifactError(
                    "integrity_error",
                    str(exc),
                    attempt_uuid=entry["attempt_uuid"],
                    phase="pending",
                ) from exc
            raise
    if not installation_synced:
        # An earlier runtime could install SQLite without syncing reused object names.
        # This barrier also syncs the directory containing the installed database.
        sync_restored_directories(settings, record, manifest["files"])
    entry["phase"] = "done"
    entry.pop("manifest_b64", None)
    persist(settings, entry)
    # Only the preceding directory sync makes it safe to admit ordinary
    # writers. Losing this second replacement can now lead only to another done.
    persist(settings, dict(entry, completion_synced=True))
    return receipt


def install_file(src, dst, item, base):
    with objects.directory_fd(dst.parent, create=True, creation_base=base) as fd:
        if not os.path.lexists(dst):
            with tempfile.TemporaryDirectory(dir=dst.parent) as stage:
                path = Path(stage) / "object"
                copy(src, path, item)
                if item["kind"] == "artifact":
                    candidate = objects.storage_candidate(path, item["size_bytes"])
                    if candidate != path:
                        objects.verified(candidate, item["sha256"], item["size_bytes"])
                    path = candidate
                # If another installer wins, verify its bytes below.
                with objects.directory_fd(path.parent) as staged, contextlib.suppress(FileExistsError):
                    objects.install_new_file(staged, path.name, fd, dst.name)
                    return
        verify_existing(dst, item)


def restore_database_error(exc):
    if store_busy(exc):
        return ArtifactError("busy", str(exc))
    # These SQLite failures can happen to a valid bundle on the restore volume.
    # Match the primary result (including extended codes), or its standard
    # message on Python 3.9/3.10, where exceptions have no result code.
    storage_errors = {
        3: "access permission denied",              # SQLITE_PERM
        6: "database table is locked",              # SQLITE_LOCKED
        8: "attempt to write a readonly database",  # SQLITE_READONLY
        9: "interrupted",                           # SQLITE_INTERRUPT
        10: "disk I/O error",                       # SQLITE_IOERR
        13: "database or disk is full",             # SQLITE_FULL
        14: "unable to open database file",         # SQLITE_CANTOPEN
        15: "locking protocol",                     # SQLITE_PROTOCOL
    }
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        storage_failure = (code & 0xFF) in storage_errors
    else:
        message = str(exc).partition(":")[0]
        storage_failure = isinstance(exc, sqlite3.OperationalError) and message in storage_errors.values()
    if storage_failure:
        return ArtifactError("io_error", str(exc))
    return ArtifactError("invalid_bundle", "Malformed restore database: " + str(exc))


def restore(settings, args, api):
    try:
        return _restore(settings, args, api)
    except (api.MemoryError, ValueError, LookupError, TypeError, RecursionError,
            sqlite3.DatabaseError, OSError) as exc:
        if isinstance(exc, ArtifactError):
            error = exc
        elif isinstance(exc, sqlite3.DatabaseError):
            error = restore_database_error(exc)
        elif isinstance(exc, (api.MemoryError, ValueError, LookupError, TypeError,
                              RecursionError, FileNotFoundError)):
            error = ArtifactError("invalid_bundle", "A restore file is missing or malformed")
        else:
            error = ArtifactError("io_error", str(exc))
        # The journal on disk is authoritative even if fsync failed after replacement.
        try:
            pending = journal(settings)
        except (ArtifactError, ValueError, OSError):
            pending = None
        if isinstance(pending, dict) and pending.get("phase") == "pending" and pending.get("attempt_uuid"):
            error.details.update(attempt_uuid=pending["attempt_uuid"], phase="pending")
        if error is exc:
            raise
        raise error from exc


def _restore(settings, args, api):
    db = settings.database
    record = ws.registration(settings)
    entry = journal(settings)
    exists = os.path.lexists(db)
    if not exists and sidecars(db):
        raise ArtifactError("restore_conflict", "Destination has SQLite sidecar files")
    attempt = args.resume_pending if args.resume_pending is not None else args.abort_pending
    if attempt is not None:
        from richi_launcher.chats import detect_chat

        if (
            detect_chat()
            or not entry
            or entry["store_uuid"] != record["uuid"]
            or entry["attempt_uuid"] != attempt
        ):
            raise ArtifactError(
                "restore_conflict", "Maintenance requires a terminal and a matching pending attempt"
            )
        if args.abort_pending is not None:
            if exists or entry["phase"] == "done":
                raise ArtifactError("restore_conflict", "Cannot cancel after installation")
            entry["phase"] = "aborted"
            entry.pop("manifest_b64", None)
            persist(settings, entry)
            return dict(status="aborted", attempt_uuid=entry["attempt_uuid"])
        if not exists and entry["phase"] == "pending":
            raise ArtifactError(
                "bundle_required",
                "Supply the original bundle or abort this pending attempt",
                attempt_uuid=entry["attempt_uuid"],
                phase="pending",
            )
        if not exists or entry["phase"] == "aborted":
            raise ArtifactError("restore_conflict", "This restore attempt has no installed database")
        return finish(settings, entry, record, api)

    bundle = objects.fullpath(args.bundle)
    with objects.regular(bundle / "manifest.json") as stream:
        raw = stream.read()
    bundle_id = hashlib.sha256(raw).hexdigest()
    # Older readers accepted UTF-16/32. Keep an already admitted attempt
    # recoverable by its exact bytes while enforcing format 1 for new bundles.
    admitted = entry and entry["bundle_id"] == bundle_id and entry["phase"] in ("pending", "done")
    manifest = json.loads(raw if admitted else raw.decode("utf-8-sig"), object_pairs_hook=unique)
    expected_paths = validate_manifest(manifest, record, api)
    if exists:
        if not entry or entry["bundle_id"] != bundle_id:
            raise ArtifactError("restore_conflict", "Refusing to replace an existing database")
        return finish(settings, entry, record, api)
    if entry and entry["phase"] == "pending" and entry["bundle_id"] != bundle_id:
        raise ArtifactError("restore_conflict", "A different restore is pending")
    actual = set()
    allowed_dirs = {Path("objects"), Path("objects/sha256"), Path("git")}
    for expected in expected_paths:
        allowed_dirs.update(Path(expected).parents)

    def unreadable_directory(exc):
        raise ArtifactError("io_error", "Could not enumerate the restore bundle: " + str(exc)) from exc

    for folder, dirs, names in os.walk(bundle, onerror=unreadable_directory):
        if any((Path(folder) / d).relative_to(bundle) not in allowed_dirs for d in dirs):
            raise ArtifactError("invalid_bundle", "Bundle contains an unlisted directory")
        if any((Path(folder) / d).is_symlink() for d in dirs):
            raise ArtifactError("invalid_bundle", "Bundle contains a symbolic link")
        actual.update((Path(folder) / f).relative_to(bundle).as_posix() for f in names)
    if actual != expected_paths:
        raise ArtifactError("invalid_bundle", "Bundle contains missing or unlisted files")
    with objects.directory_fd(db.parent, create=True, creation_base=db.parent):
        pass
    with tempfile.TemporaryDirectory(dir=db.parent, prefix=".richi-restore-") as temp:
        staged = Path(temp) / "database.sqlite3"
        desc = manifest["database"]
        copy(bundle / desc["path"], staged, desc)
        with snapshot(staged) as conn:
            validate_db(conn, record["uuid"], api, expected_schema=manifest["database_schema"])
            closure(conn, manifest)
        for item in manifest["files"]:
            verify_file(bundle / item["path"], item)
            dst = target(settings, record, item)
            if os.path.lexists(dst):
                verify_existing(dst, item)
        if not entry or entry["phase"] != "pending":
            entry = dict(
                phase="pending",
                attempt_uuid=str(uuid.uuid4()),
                bundle_id=bundle_id,
                store_uuid=record["uuid"],
                manifest_b64=base64.b64encode(raw).decode("ascii"),
            )
        with contextlib.closing(sqlite3.connect(staged)) as conn:
            conn.row_factory = sqlite3.Row
            fts_upgraded = False
            close_before = api.graph._close_trigger_current(conn, api)
            with api.transaction(conn):
                task_draft = manifest["database_schema"] >= 7 and not ws.has_task_generations(conn)
                if manifest["database_schema"] != api.SCHEMA:
                    api.graph.upgrade_artifact_schema(conn, api, manifest["database_schema"], allow_fts_drift=True)
                else:
                    api.graph.upgrade_artifact_close_trigger(conn, api)
                    fts_upgraded = bool(
                        api.graph.upgrade_fts_trigger(conn, api, allow_drift=True, verify_integrity=False)
                    )
                    if task_draft:
                        ws.install_task_generations(conn, api)
                conn.executemany(
                    "INSERT OR REPLACE INTO metadata(key,value) VALUES (?,?)",
                    [
                        ("artifact_restore_attempt", entry["attempt_uuid"]),
                        ("artifact_restore_bundle", bundle_id),
                        ("artifact_generation", entry["attempt_uuid"]),
                    ],
                )
            if manifest["database_schema"] != api.SCHEMA or task_draft or not close_before or fts_upgraded:
                validate_db(conn, record["uuid"], api, expected_schema=api.SCHEMA, allow_task_draft=False)
                closure(conn, manifest)
            # Hash and install the final live database header. The bundle stays standalone.
            if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ArtifactError("io_error", "Could not enable WAL for the restored workspace")
        entry["prepared_sha256"] = size_digest(staged)[1]
        persist(settings, entry)
        data_dir = Path(record["data_dir"])
        for item in manifest["files"]:
            dst = target(settings, record, item)
            base = data_dir if item["kind"] == "artifact" else db.parent
            install_file(bundle / item["path"], dst, item, base)
        sync_restored_directories(settings, record, manifest["files"])
        with objects.regular(staged) as stream:
            os.fsync(stream.fileno())
        if sidecars(db):
            raise ArtifactError("restore_conflict", "SQLite sidecars appeared before installation")
        with objects.directory_fd(staged.parent) as source, objects.directory_fd(db.parent) as destination:
            try:
                objects.install_new_file(source, staged.name, destination, db.name)
            except FileExistsError:
                raise ArtifactError("restore_conflict", "Refusing to replace an existing database") from None
        ws.sync_dir(db.parent)
        return finish(settings, entry, record, api, installation_synced=True)
