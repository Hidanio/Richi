"""Command boundary for the local artifact store."""

from contextlib import closing, contextmanager, ExitStack
import errno
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3

from . import artifact_objects as objects, artifact_shortlinks, artifact_workspace as workspace, artifacts, output
from .errors import ArtifactCodecUnavailable, ArtifactError, require_json1, store_busy
from .artifact_paths import intersects_managed
from .artifact_format import destination_receipt
from . import compact

ACTIONS = {
    "put": "Publish immutable files as a version of an artifact",
    "receipt": "Read the committed result of a publication by its request key",
    "link": "Associate a card with a project or a version with a task",
    "unlink": "Revoke a task's use of one exact artifact version",
    "reinstate": "Restore a revoked use of one exact artifact version",
    "list": "Browse all, general or task materials in the artifact catalog",
    "suggest": "Find catalog titles, file names and tags by word prefix",
    "tag": "Add or remove tags on an artifact card",
    "show": "Read a manifest, history or exact file dependencies",
    "diff": "Compare files and outgoing uses between two exact versions of one artifact",
    "shorten": "Create or reuse a short workspace link to an exact artifact version or file",
    "expand": "Read the canonical URI of an artifact version or file from its short link",
    "cat": "Verify the whole file and show a bounded UTF-8 preview",
    "export": "Write a verified file or tree to a new local path",
    "verify": "Check the bytes and inventory of the selected scope",
    "repack": "Verify and compress existing reachable workspace objects, or expand them for older readers",
    "backup": "Save a consistent workspace database and its reachable objects",
    "restore": "Restore a complete verified bundle to its registered workspace",
}


def add_commands(commands, limit, bounded):
    menu = commands.add_parser(
        "artifact", help="Store, retrieve and verify versioned workspace files"
    ).add_subparsers(dest="action", required=True)
    p = {k: menu.add_parser(k, help=v) for k, v in ACTIONS.items()}
    put = p["put"]
    put.add_argument("path", metavar="PATH", help="Input file, directory, or - for stdin")
    put.add_argument("--name", help="Manifest path for stdin")
    put.add_argument("--id", required=True, help="Stable artifact ID")
    put.add_argument("--base", required=True, help="0 to create, otherwise the expected head UUID")
    put.add_argument("--request-id", required=True, help="Idempotency key within this workspace")
    put.add_argument("--title", help="Display title for a new artifact")
    put.add_argument("--type", help="Type for a new artifact, such as report")
    put.add_argument(
        "--uses",
        action="append",
        default=[],
        nargs=2,
        metavar=("SOURCE_PATH", "TARGET_URI"),
        help="Link a manifest file to an exact file URI or short link (use ./-name for a leading hyphen)",
    )
    put.add_argument("--entry-path", help="Default file to open in this version")
    put.add_argument("--repo-project", help="Repository project for the measured commit")
    put.add_argument("--commit", help="Full commit ID of the measured code")
    p["receipt"].add_argument("key", help="Publication request ID")
    p["link"].add_argument(
        "target", help="Artifact ID for project membership, or exact version URI or version short link for a task"
    )
    for name in ("put", "link", "unlink", "reinstate", "list", "suggest", "tag", "show", "diff", "shorten", "expand"):
        p[name].add_argument("--project", required=name == "link", help="Workspace project ID")
    for name in ("put", "link", "list", "suggest"):
        p[name].add_argument("--task", help="Task entry ID")
    p["link"].add_argument("--role", choices=["used"], help="Record that the task used the exact version")
    for name in ("unlink", "reinstate"):
        p[name].add_argument("uri", help="Exact workspace version URI or short link")
        p[name].add_argument("--task", required=True, help="Task entry ID")
        p[name].add_argument("--role", choices=["used"], required=True, help="Correct the used role")
        p[name].add_argument("--expected-revision", type=bounded(0, 2**63 - 1, "expected-revision"),
                             required=True, metavar="N", help=f"Last observed use revision (0-{2**63 - 1})")
        p[name].add_argument("--expected-generation", required=True, metavar="UUID",
                             help="Workspace generation from the same tasks or task-history page as the revision")
        p[name].add_argument("--reason", required=True, help="Reason for the correction (1–300 characters)")
    for name in ("list", "suggest"):
        p[name].add_argument("--role", choices=["produced", "used"], help="Filter task participation by role")
        p[name].add_argument("--type", help="Filter by artifact type")
        p[name].add_argument("--tag", help="Filter cards by an exact tag")
        p[name].add_argument("--general", action="store_true", help="Select versions without a producing task in this project")
    p["list"].add_argument("--id", help="Select one artifact ID")
    p["list"].add_argument("--all-versions", action="store_true", help="List every matching version")
    p["list"].add_argument("--count", action="store_true", help="Return the total matching cards or versions without paging")
    p["suggest"].add_argument("prefix", help="Beginning of a word in a title, file name or tag")
    p["suggest"].add_argument("--limit", type=limit, default=8, help="Maximum suggestions (1-200, default 8)")
    p["tag"].add_argument("id", help="Stable artifact ID")
    p["tag"].add_argument("--add", action="append", default=[], metavar="TAG", help="Add a tag (repeatable)")
    p["tag"].add_argument("--remove", action="append", default=[], metavar="TAG", help="Remove a tag (repeatable)")
    p["tag"].add_argument("--expected-updated-at", required=True, metavar="TIMESTAMP",
                          help="Card updated_at from artifact list or entity get")
    for name in ("show", "export"):
        p[name].add_argument("uri", help="Exact workspace version or file URI, or short link")
    p["cat"].add_argument("uri", help="Exact workspace file URI or short link")
    p["diff"].add_argument("before", metavar="BEFORE_URI", help="Exact version URI or short link to compare from")
    p["diff"].add_argument("after_version", metavar="AFTER_URI", help="Exact version URI or short link to compare to")
    for name in ("shorten", "expand"):
        p[name].add_argument("uri", metavar="REF", help="Exact artifact version or file URI, or its short link")
    p["verify"].add_argument("uri", nargs="?", help="Optional exact version or file URI, or short link")
    p["repack"].add_argument("--raw", action="store_true", help="Expand all digest-addressed objects, including orphans")
    p["show"].add_argument(
        "--section",
        metavar="SECTION",
        choices=["files", "versions", "tasks", "task-history", "outgoing", "incoming"],
        help="Use outgoing or incoming for version or file links. Versions also support files, versions, tasks and task-history",
    )
    for name in ("list", "show", "diff"):
        p[name].add_argument("--after", help="Opaque continuation from the previous matching page")
        p[name].add_argument("--limit", type=limit, default=50, help="Maximum rows per page (1-200)")
    for name in ("list", "suggest", "tag", "show", "diff", "shorten", "expand", "put", "cat", "verify", "receipt", "export", "backup"):
        p[name].add_argument(
            "--max-chars",
            type=compact.max_chars,
            default=16000,
            help="Maximum serialized JSON characters (2000-100000)",
        )
    p["cat"].add_argument(
        "--max-bytes",
        type=bounded(1, 65536, "max-bytes"),
        default=65536,
        help="Maximum UTF-8 prefix bytes (1-65536)",
    )
    p["export"].add_argument("output", help="New destination file or directory")
    p["backup"].add_argument("--output", required=True, help="New destination directory for the bundle")
    mode = p["restore"].add_mutually_exclusive_group(required=True)
    mode.add_argument("bundle", nargs="?", help="Verified bundle directory")
    mode.add_argument(
        "--resume-pending", metavar="ATTEMPT_UUID", help="Continue an installed pending restore"
    )
    mode.add_argument(
        "--abort-pending", metavar="ATTEMPT_UUID", help="Cancel a pending restore before installation"
    )


def protected(settings, record):
    db = settings.database
    return [
        db,
        *(Path(str(db) + s) for s in ("-wal", "-shm", "-journal")),
        workspace.store_root(record),
        db.parent / "artifacts" / "git",
        workspace.registry_path(),
        workspace.guard_path(settings),
        workspace.guard_path(settings).with_suffix(".inventory.lock"),
        workspace.journal_path(settings),
        settings.config_file,
    ]


def destination(value, blocked, *, directory=False):
    path = objects.fullpath(value, new_directory=directory)
    if intersects_managed(path, blocked):
        raise ArtifactError("invalid_path", "Destination intersects a managed workspace path")
    try:
        with objects.directory_fd(path.parent):
            pass
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ArtifactError("invalid_path", "Destination parent must be an existing directory") from exc
    if os.path.lexists(path):
        raise ArtifactError("destination_exists", "Destination already exists")
    return path


def read_published(catalog, file, **options):
    with objects.object_integrity(file["sha256"]):
        return objects.verified(
            objects.blob_path(catalog.root, file["sha256"]), file["sha256"], file["size_bytes"], **options
        )


def cat(catalog, args, version, file):
    if not file:
        raise ArtifactError("invalid_reference", "cat requires a file URI")
    preview = read_published(catalog, file, preview=args.max_bytes)
    result = dict(status="ok", binary=preview is None, size_bytes=file["size_bytes"], sha256=file["sha256"])
    if preview is None:
        uri = args.uri if artifact_shortlinks.is_short(args.uri) else catalog.uri(version, file["path"])
        result["read_more"] = {"args": ["artifact", "export", uri, "NEW_PATH"]}
        return catalog.bounded(result, args)

    def prefix(n):
        value = preview[:n]
        length = len(value.encode("utf-8"))
        return dict(result, text=value, returned_bytes=length, truncated=length < file["size_bytes"])

    low, high = 0, len(preview)
    while low < high:
        mid = (low + high + 1) // 2
        if len(output.rendered(prefix(mid))) <= args.max_chars:
            low = mid
        else:
            high = mid - 1
    return prefix(low)


def export(catalog, args, blocked, files, *, single_file):
    path = destination(args.output, blocked, directory=not single_file)
    size = sum(row["size_bytes"] for row in files)
    result = destination_receipt(
        dict(status="ok", path=str(path), file_count=len(files), size_bytes=size), args.max_chars
    )
    with objects.directory_fd(path.parent) as destination_fd:
        # Keep this parent pinned through staging and publication, even if its name is moved.
        with objects.scratch_directory(destination_fd) as staging_fd:
            directory_names = {}
            with objects.subtree(staging_fd, ["tree"], directory_names) as tree_fd:
                for row in files:
                    parts = ["output"] if single_file else row["path"].split("/")
                    with objects.subtree(tree_fd, parts[:-1], directory_names) as parent:
                        try:
                            fd = os.open(parts[-1], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
                        except FileExistsError:
                            raise ArtifactError("invalid_path", "Manifest paths collide on the destination filesystem") from None
                        with os.fdopen(fd, "wb") as stream:
                            read_published(catalog, row, sink=stream)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.fsync(parent)
                if single_file:
                    try:
                        objects.install_new_file(tree_fd, "output", destination_fd, path.name)
                    except FileExistsError:
                        raise ArtifactError("destination_exists", "Destination already exists") from None
                    os.fsync(destination_fd)
                else:
                    objects.rename_new(staging_fd, "tree", destination_fd, path.name)
    return result


def version_objects(db, version, file):
    sql = """SELECT DISTINCT f.sha256,b.size_bytes FROM artifact_files f JOIN artifact_blobs b USING(sha256)
             WHERE f.entity_id=? AND f.version_uid=?"""
    params = (version["entity_id"], version["version_uid"])
    if file is not None:
        sql += " AND f.path=?"
        params += (file["path"],)
    rows = db.execute(sql + " LIMIT ?", params + (objects.MAX_FILES + 1,)).fetchall()
    if len(rows) > objects.MAX_FILES:
        raise ArtifactError("limit_exceeded", "Too many objects in the verification manifest")
    return rows


def workspace_objects(db):
    # The inventory lock keeps the published set fixed. Finish each SQLite
    # statement before yielding bytes to verify so ordinary writers can checkpoint.
    after = ""
    while True:
        page = db.execute("""SELECT b.sha256,b.size_bytes FROM artifact_blobs b WHERE b.sha256>?
            AND EXISTS (SELECT 1 FROM artifact_files f WHERE f.sha256=b.sha256)
            ORDER BY b.sha256 LIMIT 256""", (after,)).fetchall()
        if not page:
            return
        yield from page
        after = page[-1][0]


@contextmanager
def inventory_entries(directory):
    """Uncreated object and staging directories have an empty inventory."""
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(objects.directory_fd(directory))
        except FileNotFoundError:
            yield ()
        else:
            with os.scandir(fd) as entries:
                yield entries


def raw_repack_objects(db, root):
    yield from workspace_objects(db)
    base = root / "blobs" / "sha256"
    with inventory_entries(base) as shards:
        for shard in shards:
            if not re.fullmatch(r"[a-f0-9]{2}", shard.name):
                continue
            # Finish scanning this directory before replacing any entries in it.
            orphans = []
            with inventory_entries(base / shard.name) as entries:
                names = (file.name for file in entries
                         if file.name.startswith(shard.name) and re.fullmatch(r"[a-f0-9]{64}", file.name))
                while batch := list(islice(names, 256)):
                    values = ",".join(["(?)"] * len(batch))
                    rows = db.execute(f"""WITH names(sha) AS (VALUES {values})
                        SELECT sha FROM names WHERE NOT EXISTS (
                          SELECT 1 FROM artifact_files WHERE sha256=names.sha)""", batch)
                    orphans.extend(row[0] for row in rows)
            for sha in orphans:
                yield sha, None


def verify(catalog, args, rows, version=None, *, cancel=None):
    db = catalog.conn
    summary = dict(
        status="ok",
        checked=0,
        unique_bytes=0,
        stored_bytes=0,
        compressed_objects=0,
        codec_unavailable=0,
        missing=0,
        corrupt=0,
        orphan_count=0 if version is None else None,
        orphan_bytes=0 if version is None else None,
        io_errors=0,
        complete=True,
        examples=[],
        examples_truncated=False,
    )

    def report(field, sha):
        summary[field] += 1
        if len(summary["examples"]) == 12:
            summary["examples_truncated"] = True
            return
        sample = {"kind": field, "sha256": sha, "versions": []}
        summary["examples"].append(sample)
        try:
            versions = (version,) if version is not None else db.execute(
                """SELECT DISTINCT f.entity_id,f.version_uid FROM artifact_files f WHERE f.sha256=?
                   ORDER BY f.entity_id,f.version_uid LIMIT 4""", (sha,))
            sample["versions"].extend(catalog.uri(v) for v in versions)
        except sqlite3.Error:
            summary["examples_truncated"] = True
            raise

    def check_reachable():
        for sha, size in rows:
            if cancel is not None and cancel.is_set():
                raise ArtifactError("unavailable", "Server is shutting down")
            try:
                stored = objects.verified(objects.blob_path(catalog.root, sha), sha, size)
                summary["checked"] += 1
                summary["unique_bytes"] += size
                summary["stored_bytes"] += stored
                summary["compressed_objects"] += int(stored < size)
            except FileNotFoundError:
                report("missing", sha)
            except ArtifactCodecUnavailable:
                summary["complete"] = False
                report("codec_unavailable", sha)
            except ArtifactError:
                report("corrupt", sha)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    report("corrupt", sha)
                else:
                    summary["complete"] = False
                    report("io_errors", sha)

    def inventory():
        base = catalog.root / "blobs" / "sha256"
        with inventory_entries(base) as shards:
            for shard in shards:
                if cancel is not None and cancel.is_set():
                    raise ArtifactError("unavailable", "Server is shutting down")
                with objects.directory_fd(base / shard.name) as shard_fd, os.scandir(shard_fd) as entries:
                    for item in entries:
                        if cancel is not None and cancel.is_set():
                            raise ArtifactError("unavailable", "Server is shutting down")
                        name = item.name
                        if (
                            not db.execute(
                                "SELECT 1 FROM artifact_files WHERE sha256=?", (name,)
                            ).fetchone()
                            or name[:2] != shard.name
                        ):
                            report("orphan_count", name)
                            summary["orphan_bytes"] += item.stat(follow_symlinks=False).st_size
        with inventory_entries(catalog.root / "tmp") as entries:
            summary["staging_count"] = sum(1 for _ in entries)

    code = None
    try:
        check_reachable()
        if version is None:
            inventory()
    except (OSError, sqlite3.Error) as exc:
        summary["complete"] = False
        if store_busy(exc):
            code = "busy"
        else:
            summary["io_errors"] += 1
    message = "Verification found unreadable or damaged objects"
    if summary["missing"] or summary["corrupt"]:
        code = "integrity_error"
    elif summary["codec_unavailable"]:
        code = "codec_unavailable"
        message = ArtifactCodecUnavailable.message
    elif summary["io_errors"]:
        code = "io_error"
        message = "Could not finish reading the workspace during verification"
    elif code == "busy":
        message = "The workspace is busy; retry verification"
    if code:
        summary["status"] = "error"
    elif summary["orphan_count"]:
        summary["status"] = "warnings"
    while summary["examples"]:
        if code:
            # memory.main writes errors as single-line JSON with default separators and a final newline.
            length = len(json.dumps(dict(error=message, code=code, **summary), ensure_ascii=False)) + 1
        else:
            length = len(output.rendered(summary))
        if length <= args.max_chars:
            break
        summary["examples"].pop()
        summary["examples_truncated"] = True
    if code:
        raise ArtifactError(code, message, **summary)
    return summary


def scoped_catalog(conn, record, args, api):
    project = None
    requested = getattr(args, "project", None)
    scoped_action = args.action in (
        "show", "diff", "shorten", "expand", "unlink", "reinstate", "cat", "export", "download"
    ) or (args.action == "verify" and getattr(args, "uri", None) is not None)
    if requested is not None and (args.project_path or scoped_action):
        try:
            api.identifier(requested, "project")
        except api.MemoryError as exc:
            if exc.code:
                raise
            raise ArtifactError("invalid_reference", str(exc)) from exc
    if args.project_path:
        project = api.projects.ensure_project_context(conn, args.project_path)["id"]
        if requested not in (None, project):
            raise ArtifactError("project_mismatch", "Explicit project differs from repository context")
    elif scoped_action:
        project = requested
    return artifacts.Catalog(conn, record, project, api)


def run(settings, args, api, *, enrich=None):
    if (args.project_path or getattr(args, "project", None) is not None) and (
        args.action in ("backup", "restore", "repack")
        or (args.action == "verify" and getattr(args, "uri", None) is None)
    ):
        raise ArtifactError("project_mismatch", "This operation requires the whole workspace")
    if args.action == "restore":
        from . import artifact_backup

        try:
            with workspace.operation_lock(settings, inventory=True, create=True):
                return artifact_backup.restore(settings, args, api)
        except OSError as exc:
            raise ArtifactError("io_error", str(exc)) from exc
    workspace.check_pending(settings)
    writing = args.action in ("put", "link", "unlink", "reinstate", "tag", "shorten")
    try:
        with closing(api.connect(settings.database, readonly=not writing)) as conn:
            schema = conn.execute("PRAGMA user_version").fetchone()[0]
            if schema not in api.SUPPORTED_VERSIONS and schema != api.SCHEMA:
                if schema == 0:
                    raise ArtifactError("migration_required", "Run explicit richi migrate for artifact storage")
                raise api.MemoryError(
                    "Unsupported schema version {}; this CLI supports schemas 1 through {}. No migration was attempted.".format(
                        schema, api.SCHEMA
                    )
                )
            legacy_read = (schema == 6 and not writing and args.action != "repack"
                           and getattr(args, "section", None) != "task-history")
            full_artifact = schema == api.SCHEMA or schema in range(7, api.SCHEMA + 1)
            if not full_artifact and not legacy_read:
                raise ArtifactError("migration_required", "Run explicit richi migrate for artifact storage")
            record = workspace.registration(settings, conn)
            blocked = protected(settings, record)
            if args.action == "put":
                with workspace.operation_lock(settings, inventory=True):
                    return scoped_catalog(conn, record, args, api).put(args, blocked)
            if args.action == "backup":
                from . import artifact_backup

                return artifact_backup.backup(
                    settings, conn, record, destination(args.output, blocked, directory=True), api, args.max_chars
                )
            cancel = getattr(args, "cancel", None)
            if args.action == "verify" and getattr(args, "uri", None) is None:
                with workspace.operation_lock(settings, inventory=True, exclusive=True):
                    return verify(scoped_catalog(conn, record, args, api), args, workspace_objects(conn), cancel=cancel)
            if args.action == "repack":
                if not args.raw and objects.bz2 is None:
                    raise ArtifactCodecUnavailable()
                with workspace.operation_lock(settings, inventory=True, exclusive=True):
                    root = workspace.store_root(record)
                    rows = raw_repack_objects(conn, root) if args.raw else workspace_objects(conn)
                    return objects.repack(root, Path(record["data_dir"]), rows, raw=args.raw, cancel=cancel)
            if args.action in ("cat", "export", "verify"):
                # Capture visibility and the immutable manifest together, then release the
                # WAL snapshot before reading or syncing potentially large files.
                with api.transaction(conn, write=False):
                    catalog = scoped_catalog(conn, record, args, api)
                    version, file = catalog.lookup(args.uri)
                    if args.action == "export":
                        files = [file] if file else list(
                            islice(catalog.file_descriptors(version), objects.MAX_FILES + 1)
                        )
                        if len(files) > objects.MAX_FILES:
                            raise ArtifactError("limit_exceeded", "Too many files in the export manifest")
                    elif args.action == "verify":
                        rows = version_objects(conn, version, file)
                if args.action == "cat":
                    return cat(catalog, args, version, file)
                if args.action == "verify":
                    return verify(catalog, args, rows, version, cancel=cancel)
                return export(catalog, args, blocked, files, single_file=file is not None)
            with api.transaction(conn, write=writing):
                catalog = scoped_catalog(conn, record, args, api)
                if args.action == "suggest" or (args.action == "list" and args.tag is not None):
                    require_json1(conn)
                if args.action == "list":
                    result = catalog.listing(args)
                elif args.action == "suggest":
                    from . import artifact_suggestions

                    result = artifact_suggestions.suggest(catalog, args)
                elif args.action == "tag":
                    from . import artifact_tags

                    return artifact_tags.update(catalog, args)
                elif args.action == "show":
                    result = catalog.show(args)
                elif args.action in ("shorten", "expand"):
                    version, file = catalog.lookup(args.uri)
                    uri = catalog.uri(version, file["path"] if file is not None else None)
                    if args.action == "shorten":
                        return catalog.bounded({"status": "ok", "short_uri": artifact_shortlinks.shorten(conn, uri)}, args)
                    result = catalog.bounded({"status": "ok", "uri": uri}, args)
                elif args.action == "diff":
                    from . import artifact_diff

                    result = artifact_diff.compare(catalog, args)
                elif args.action == "link":
                    return catalog.link(args)
                elif args.action in ("unlink", "reinstate"):
                    from . import artifact_task_uses

                    return artifact_task_uses.correct(catalog, args)
                else:
                    result = catalog.bounded(catalog.receipt(catalog.publication(args.key), "found"), args)
                if enrich is not None and not writing:
                    result = enrich(conn, catalog, result)
                return result
    except api.MemoryError as exc:
        if exc.code:
            raise
        raise ArtifactError("invalid_reference", str(exc)) from exc
    except FileNotFoundError as exc:
        if args.action == "export":
            raise ArtifactError("invalid_path", "Export destination is unavailable") from exc
        raise ArtifactError("not_found", "Requested file or object is missing") from exc
    except OSError as exc:
        raise ArtifactError("io_error", str(exc)) from exc
