"""Workspace-scoped publication and reads of immutable artifact versions."""

import json
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid

from . import artifact_catalog, artifact_objects as objects, artifact_shortlinks, artifact_task_uses, output
from .artifact_format import digest
from .errors import ArtifactError
from .artifact_paths import intersects_managed
from .artifact_workspace import metadata, store_root


def validate_title(title):
    if not title.strip() or len(title) > 512:
        raise ArtifactError("invalid_reference", "An artifact title must contain 1–512 characters")


def projects(conn, entity):
    return [
        r[0]
        for r in conn.execute(
            "SELECT project_id FROM artifact_projects WHERE entity_id=? ORDER BY project_id", (entity,)
        )
    ]


def inferred_project(conn, entity, task):
    if task is None:
        rows = conn.execute("SELECT project_id FROM artifact_projects WHERE entity_id=? LIMIT 2", (entity,))
    else:
        rows = conn.execute("SELECT project_id FROM entry_projects WHERE entry_id=? LIMIT 2", (task,))
    candidates = rows.fetchall()
    if len(candidates) != 1:
        raise ArtifactError("project_mismatch", "Specify one project for the publication")
    return candidates[0][0]


def measured_repository(path, commit):
    from . import git_evidence

    if not path:
        raise ArtifactError("invalid_reference", "The measured project has no registered repository")
    try:
        checkout = Path(path).expanduser().resolve()
        common = git_evidence.local_common_dir(checkout).stat()
        resolved = git_evidence._resolve(checkout, commit)
    except git_evidence.GitTimeoutError as exc:
        raise ArtifactError("busy", "Local Git validation timed out; retry publication") from exc
    except (git_evidence.GitEvidenceError, OSError, RuntimeError) as exc:
        raise ArtifactError("invalid_reference", "Cannot resolve the measured Git commit: " + str(exc)) from exc
    if resolved != commit:
        raise ArtifactError("invalid_reference", "Measured commit does not match the supplied OID")
    return common.st_dev, common.st_ino


def recheck_measured_repository(path, identity, commit):
    from . import git_evidence

    # A checkout can move on disk while its registered path stays the same.
    with git_evidence.operation_deadline(time.monotonic() + 2):
        if measured_repository(path, commit) != identity:
            raise ArtifactError("invalid_reference", "The measured repository has changed")


class Catalog:
    def __init__(self, conn, record, project, api):
        self.conn = conn
        self.uid = record["uuid"]
        self.data_dir = Path(record["data_dir"])
        self.root = store_root(record)
        self.project = project
        self.api = api
        self.generation = metadata(conn, "artifact_generation")
        self.use_corrections = conn.execute("PRAGMA user_version").fetchone()[0] >= 7

    def lookup(self, uri, *, unrestricted=False, version_only=False):
        if version_only and objects.ID.fullmatch(uri):
            raise ArtifactError("invalid_reference", "Expected an exact artifact version URI")
        project = None if unrestricted else self.project
        entity, uid, path = objects.parse(artifact_shortlinks.expand(self.conn, uri, project=project), self.uid)
        if version_only and path is not None:
            raise ArtifactError("invalid_reference", "Expected a version URI without a file path")
        version = self.conn.execute(
            "SELECT * FROM artifact_versions WHERE entity_id=? AND version_uid=? AND closed=1", (entity, uid)
        ).fetchone()
        if not version or (not unrestricted and not self.visible(entity)):
            raise ArtifactError("not_found", "Artifact version not found")
        file = None
        if path is not None:
            file = self.conn.execute(
                """SELECT path,mime,sha256,size_bytes FROM artifact_files JOIN artifact_blobs USING(sha256)
                WHERE entity_id=? AND version_uid=? AND path=?""",
                (entity, uid, path),
            ).fetchone()
            if not file:
                raise ArtifactError("not_found", "Artifact file not found")
        return version, file

    def visible(self, entity):
        return not self.project or self.conn.execute(
            "SELECT 1 FROM artifact_projects WHERE entity_id=? AND project_id=?", (entity, self.project)
        ).fetchone() is not None

    def publication(self, key):
        return self.conn.execute(
            "SELECT * FROM artifact_versions WHERE request_id=? AND closed=1", (key,)
        ).fetchone()

    def receipt(self, version, status):
        if not version or (self.project and version["project_id"] != self.project):
            raise ArtifactError("not_found", "Publication receipt not found")
        n, size = self.conn.execute(
            """SELECT count(*),sum(size_bytes) FROM artifact_files JOIN artifact_blobs USING(sha256)
            WHERE entity_id=? AND version_uid=?""",
            (version["entity_id"], version["version_uid"]),
        ).fetchone()
        return dict(
            status=status,
            artifact_id=version["entity_id"][9:],
            version=version["version"],
            version_uid=version["version_uid"],
            version_uri=self.uri(version),
            project_id=version["project_id"],
            file_count=n,
            size_bytes=size,
        )

    def uri(self, version, path=None):
        return objects.address(self.uid, version["entity_id"], version["version_uid"], path)

    def file_descriptors(self, version, after=None):
        return self.conn.execute(
            """SELECT f.rowid AS file_id,f.path,f.mime,f.sha256,b.size_bytes
               FROM artifact_files f JOIN artifact_blobs b USING(sha256)
               WHERE f.entity_id=? AND f.version_uid=? AND f.path>? ORDER BY f.path""",
            (version["entity_id"], version["version_uid"], after["path"] if after else ""),
        )

    def file_rows(self, version, after=None):
        for row in self.file_descriptors(version, after):
            file = dict(row)
            file_id = file.pop("file_id")
            file["uri"] = self.uri(version, file["path"])
            yield file_id, file

    @staticmethod
    def bounded(result, args):
        required = len(output.rendered(result))
        if required > args.max_chars:
            raise ArtifactError("budget_too_small", "Increase --max-chars", required_chars=required)
        return result

    def cursor(self, args, scope, *, section, version=None):
        scope_key = digest([self.uid, self.generation, self.project, scope])
        after = getattr(args, "after", None)
        if after is None:
            return scope_key, None
        if section == "task-history":
            history_scope = (version["entity_id"], version["version_uid"], self.project)
            return scope_key, artifact_task_uses.history_after(self.conn, scope_key, after, history_scope)
        key, _, checksum = after.partition(".")
        if section not in {"tasks", "version-incoming", "version-outgoing"} and key == scope_key and re.fullmatch(r"[0-9a-f]{64}", checksum):
            # Older runtimes issued scope + a one-way hash of the sort key.
            # That first continuation must locate the old row once.
            return scope_key, None
        version_key = section in {"rows", "versions"}
        valid_key = objects.valid_uuid(key) if version_key else re.fullmatch(r"[1-9][0-9]{0,18}", key)
        if not valid_key or checksum != digest([scope_key, key]):
            raise ArtifactError("invalid_cursor", "Cursor does not match this catalog query")
        # A compact row id keeps file paths and task membership keys out of the token.
        if section == "tasks":
            row = self.conn.execute(
                """SELECT project_id,task_id,role FROM artifact_tasks WHERE rowid=? AND version_uid=?
                   AND (? IS NULL OR project_id=?)""", (key, version["version_uid"], self.project, self.project)
            ).fetchone()
        elif section in {"version-incoming", "version-outgoing"}:
            near, far = ("src", "dst") if section == "version-outgoing" else ("dst", "src")
            row = self.conn.execute(
                f"""SELECT {near}_path,relation,{far}_id,{far}_version_uid,{far}_path FROM artifact_file_links
                    WHERE rowid=? AND {near}_id=? AND {near}_version_uid=?""",
                (key, version["entity_id"], version["version_uid"]),
            ).fetchone()
        elif not version_key:
            row = self.conn.execute(
                "SELECT entity_id,version_uid,path FROM artifact_files WHERE rowid=?", (key,)
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT entity_id,version FROM artifact_versions WHERE version_uid=? AND closed=1", (key,)
            ).fetchone()
        if not row:
            raise ArtifactError("invalid_cursor", "Cursor does not identify a result")
        return scope_key, row

    def page(self, result, section, rows, args, scope_key, *, allow_empty=False):
        limit = getattr(args, "limit", 50)
        rows = iter(rows)
        after = getattr(args, "after", None)
        if after and after.startswith(scope_key + "."):
            if section == "rows":
                field = "matched_version_uri" if args.all_versions else "artifact_id"
            else:
                field = {"files": "uri", "versions": "version_uri",
                         "outgoing": "target_uri", "incoming": "source_uri"}[section]
            last_digest = after.partition(".")[2]
            for _, row in rows:
                if digest(row[field]) == last_digest:
                    break
            else:
                raise ArtifactError("invalid_cursor", "Cursor does not identify a result")
        page = []
        result.update({section: page, "has_more": False, "next_after": None})
        current = next(rows, None)
        while current is not None:
            key, row = current
            following = next(rows, None)
            previous = result["next_after"]
            token = str(key) + "." + digest([scope_key, str(key)]) if following else None
            page.append(row)
            result.update(has_more=following is not None, next_after=token)
            length = len(output.rendered(result))
            if length > args.max_chars and len(page) == 1 and section == "rows" and row["tags"]:
                # Pretty-printed tags may exceed the budget even when their stored
                # JSON fits. Keep the card and its cursor usable at small budgets.
                row.update(tags=[], tags_truncated=True,
                           read_more={"args": ["entity", "get", "artifact:" + row["artifact_id"]]})
                length = len(output.rendered(result))
            if length > args.max_chars:
                page.pop()
                if not page and not allow_empty:
                    raise ArtifactError("budget_too_small", "Increase --max-chars", required_chars=length)
                result.update(has_more=True, next_after=previous)
                if not page:
                    result["read_more"] = {"args": ["artifact", "show", result["version_uri"], "--section", "files"]}
                break
            if len(page) == limit:
                break
            current = following
        return self.bounded(result, args)

    def show(self, args):
        version, file = self.lookup(args.uri)
        section = args.section or (None if file else "files")
        result = dict(
            status="ok",
            artifact_id=version["entity_id"][9:],
            version=version["version"],
            version_uid=version["version_uid"],
            version_uri=self.uri(version),
            entry_path=version["entry_path"],
            repo_project=version["repo_project"],
            commit_oid=version["commit_oid"],
        )
        if file:
            result["file"] = dict(file, uri=self.uri(version, file["path"]))
            if not section:
                scope_args = ["--project=" + self.project] if self.project is not None else []
                result["read_more"] = [
                    {"args": ["artifact", "show", result["file"]["uri"], "--section", direction, *scope_args]}
                    for direction in ("incoming", "outgoing")
                ]
                return self.bounded(result, args)
            if section not in {"incoming", "outgoing"}:
                raise ArtifactError("invalid_reference", "File sections are incoming and outgoing")
        elif section not in {"files", "versions", "tasks", "task-history", "incoming", "outgoing"}:
            raise ArtifactError("invalid_reference", "Unsupported version section")
        if section == "task-history" and self.project is None:
            raise ArtifactError("project_mismatch", "Task history requires --project or --project-path")
        if self.use_corrections and section in {"tasks", "task-history"}:
            result["generation"] = self.generation

        scope = [self.uri(version, file["path"] if file else None), section]
        links = section in {"incoming", "outgoing"}
        cursor_section = "version-" + section if links and not file else section
        scope_key, after = self.cursor(args, scope, section=cursor_section, version=version)
        if links:
            rows = self.relations(version, file["path"] if file else None, section, after)
        elif section == "files":
            rows = self.file_rows(version, after)
        elif section == "tasks":
            rows = self.task_rows(version, after)
        elif section == "task-history":
            history_scope = (version["entity_id"], version["version_uid"], self.project)
            rows = artifact_task_uses.history_rows(self.conn, history_scope, after)
        else:
            rows = (
                (r["version_uid"], dict(
                    version=r["version"],
                    version_uid=r["version_uid"],
                    version_uri=self.uri(r),
                    parent_uid=r["parent_uid"],
                    repo_project=r["repo_project"],
                    commit_oid=r["commit_oid"],
                ))
                for r in self.conn.execute(
                    """SELECT * FROM artifact_versions WHERE entity_id=? AND version>? AND closed=1
                       ORDER BY version""", (version["entity_id"], after["version"] if after else 0)
                )
            )
        return self.page(result, section, rows, args, scope_key)

    def task_rows(self, version, after):
        if self.use_corrections:
            sql = "SELECT membership_id,project_id,task_id,role,revision FROM artifact_active_tasks"
        else:
            sql = "SELECT rowid AS membership_id,project_id,task_id,role FROM artifact_tasks"
        sql += " WHERE entity_id=? AND version_uid=?"
        lower = tuple(after) if after is not None else ("", "", "")
        params = (version["entity_id"], version["version_uid"])
        if self.project is not None:
            sql += " AND project_id=? AND (task_id,role)>(?,?)"
            params += (self.project, *lower[1:])
        else:
            sql += " AND (project_id,task_id,role)>(?,?,?)"
            params += lower
        for row in self.conn.execute(sql + " ORDER BY project_id,task_id,role", params):
            membership = dict(row)
            membership_id = membership.pop("membership_id")
            if membership["role"] == "produced":
                membership.pop("revision", None)
            yield membership_id, membership

    def relations(self, version, path, direction, after):
        near, far = ("src", "dst") if direction == "outgoing" else ("dst", "src")
        far_key = f"l.{far}_id,l.{far}_version_uid,l.{far}_path"
        params = (version["entity_id"], version["version_uid"])
        if path is None:
            # One far file can occur on several edges of a version. Seek by the
            # whole link index and identify the continuation by the edge rowid.
            # The schema constrains relation to 'uses'. Keeping that column in
            # index order avoids sorting all edges of a heavily referenced file.
            row_id = "l.rowid"
            sort_key = f"l.{near}_path,l.relation,{far_key}"
            where = f"l.{near}_id=? AND l.{near}_version_uid=?"
            if after:
                where += f" AND ({sort_key})>(?,?,?,?,?)"
                params += tuple(after)
        else:
            row_id = "f.rowid"
            sort_key = far_key
            where = f"l.{near}_id=? AND l.{near}_version_uid=? AND l.{near}_path=? AND l.relation='uses'"
            params += (path,)
            if after:
                where += f" AND ({far_key})>(?,?,?)"
                params += (after["entity_id"], after["version_uid"], after["path"])
        sql = f"""SELECT {row_id} AS cursor_id,l.{near}_path AS local_path,f.entity_id,f.version_uid,f.path,f.sha256
            FROM artifact_file_links l JOIN artifact_files f ON (f.entity_id,f.version_uid,f.path)=({far_key})
            WHERE {where}"""
        if self.project and direction == "incoming":
            sql += " AND EXISTS(SELECT 1 FROM artifact_projects p WHERE p.entity_id=l.src_id AND p.project_id=?)"
            params += (self.project,)
        for row in self.conn.execute(sql + " ORDER BY " + sort_key, params):
            link = self.relation_descriptor(row, direction)
            if path is None:
                link[near + "_path"] = row["local_path"]
            yield row["cursor_id"], link

    def relation_descriptor(self, row, direction):
        field = "source_uri" if direction == "incoming" else "target_uri"
        link = {"relation": "uses", field: self.uri(row, row["path"])}
        if direction == "incoming" or self.visible(row["entity_id"]):
            link["sha256"] = row["sha256"]
        else:
            link["external_project"] = True
        return link

    def listing(self, args):
        filters = artifact_catalog.filters_for(args, self.project or args.project)
        tasks = artifact_catalog.task_table(self.use_corrections)
        if args.count:
            if args.after is not None:
                raise ArtifactError("invalid_reference", "--count cannot be combined with --after")
            sql, params = artifact_catalog.selection_sql(filters, count=True, tasks=tasks)
            count = self.conn.execute(sql, params).fetchone()[0]
            unit = "versions" if filters["all"] else "cards"
            return self.bounded({"status": "ok", "count": count, "unit": unit}, args)
        scope_key, after = self.cursor(args, ["list", filters], section="rows")

        def rows():
            for r in artifact_catalog.listing_rows(self.conn, filters, after, tag_budget=args.max_chars, tasks=tasks):
                card = dict(
                    artifact_id=r["entity_id"][9:],
                    title=r["title"],
                    artifact_type=r["artifact_type"],
                    version=r["version"],
                    project_id=r["project_id"],
                    roles=[role for role in ("produced", "used") if r[role]],
                    updated_at=r["updated_at"],
                    tags=json.loads(r["tags"]) if r["tags"] is not None else [],
                    matched_version_uri=self.uri(r),
                    latest_version_uri=objects.address(self.uid, r["entity_id"], r["head"]),
                )
                if r["project_id"] is not None and r["project_id"] != r["publication_project"]:
                    card["external_project"] = True
                if r["long_title"]:
                    card["title_truncated"] = True
                if r["tags"] is None:
                    card["tags_truncated"] = True
                if r["long_title"] or r["tags"] is None:
                    card["read_more"] = {"args": ["entity", "get", r["entity_id"]]}
                yield r["version_uid"], card

        return self.page({"status": "ok"}, "rows", rows(), args, scope_key)

    def link(self, args):
        if args.task is not None:
            self.api.identifier(args.task, "task")
        self.api.require_project(self.conn, args.project)
        if (args.task is not None or args.role is not None
                or args.target.startswith("richi:") or artifact_shortlinks.is_short(args.target)):
            if not (args.task and args.role == "used"):
                raise ArtifactError("invalid_reference", "Link an exact version with --task and --role used")
            target = artifact_shortlinks.expand(self.conn, args.target, project=self.project or args.project)
            version, _ = self.lookup(target, version_only=True)
            if args.project not in projects(self.conn, version["entity_id"]):
                raise ArtifactError(
                    "project_mismatch", "Expected a version belonging to the selected project"
                )
            artifact_task_uses.require_task(self.conn, args.task, args.project)
            key = (version["entity_id"], version["version_uid"], args.project, args.task)
            last = artifact_task_uses.latest(self.conn, key)
            if last is not None and last["state"] == "revoked":
                raise ArtifactError("link_revoked", "This use was revoked. Read its history before reinstating it.",
                                    read_more={"args": ["artifact", "show", self.uri(version), "--section",
                                                        "task-history", "--project=" + args.project]})
            result = self.conn.execute(
                "INSERT OR IGNORE INTO artifact_tasks VALUES (?,?,?,?, 'used')", key,
            )
        else:
            entity = "artifact:" + args.target
            if not self.conn.execute(
                "SELECT 1 FROM artifact_catalog WHERE entity_id=?", (entity,)
            ).fetchone():
                raise ArtifactError("not_found", "Artifact not found")
            result = self.conn.execute(
                "INSERT OR IGNORE INTO artifact_projects VALUES (?,?)", (entity, args.project)
            )
        return {"status": "created" if result.rowcount else "existing"}

    def put(self, args, blocked):
        if not objects.ID.fullmatch(args.id) or not (args.base == "0" or objects.valid_uuid(args.base)):
            raise ArtifactError("invalid_reference", "Expected an artifact ID and --base 0 or a version UUID")
        if (
            not args.request_id.isprintable()
            or not 1 <= len(args.request_id) <= 200
            or (args.type is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.type))
        ):
            raise ArtifactError("invalid_reference", "Invalid publication metadata")
        for field in ("project", "task", "repo_project"):
            value = getattr(args, field)
            if value is not None:
                self.api.identifier(value, field)
        if (args.repo_project is None) != (args.commit is None) or (
            args.commit is not None and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", args.commit)
        ):
            raise ArtifactError(
                "invalid_reference", "Use a repository project and its full hexadecimal commit ID together"
            )
        if args.entry_path is not None:
            objects.relative(args.entry_path)
        entity = "artifact:" + args.id
        selected_project = args.project or self.project
        with self.api.transaction(self.conn, write=False):
            saved = self.publication(args.request_id)
            # Older receipts keep their original title bytes in the request digest.
            if saved is None and args.title is not None:
                validate_title(args.title)
            project = selected_project
            if saved:
                if project is not None and saved["project_id"] != project:
                    raise ArtifactError("not_found", "Publication receipt not found")
                project = saved["project_id"]
            if project is None:
                project = inferred_project(self.conn, entity, args.task)
            self.api.require_project(self.conn, project)
            memberships = projects(self.conn, entity)
            if saved is None and memberships and project not in memberships:
                raise ArtifactError("project_mismatch", "First link this artifact to the publication project")
            allowed_projects = [project]
            if saved and selected_project is None:
                # An unscoped request with a colliding request_id still checks its own
                # target project so check() can report request_conflict instead of not_found.
                try:
                    inferred = inferred_project(self.conn, entity, args.task)
                except ArtifactError:
                    inferred = None
                if inferred and inferred not in allowed_projects:
                    allowed_projects.append(inferred)
            uses = set()
            for source, uri in args.uses:
                expanded = _expand_use_uri(self.conn, uri, allowed_projects)
                target, uid, path = objects.parse(expanded, self.uid)
                if path is None:
                    raise ArtifactError("invalid_reference", "A uses dependency needs a file URI")
                if source.startswith("./-"):
                    source = source[2:]
                uses.add((objects.relative(source), objects.address(self.uid, target, uid, path)))
        if len(uses) > 1000:
            raise ArtifactError("limit_exceeded", "Too many file dependencies")
        if args.path == "-":
            if not args.name:
                raise ArtifactError("invalid_path", "Stdin requires --name")
            objects.relative(args.name)
        else:
            if args.name is not None:
                raise ArtifactError("invalid_path", "--name is for stdin")
            input_path = objects.fullpath(args.path)
            if intersects_managed(input_path, blocked):
                raise ArtifactError("invalid_path", "Input intersects a managed workspace path")
        temp = self.root / "tmp"
        with objects.directory_fd(temp, create=True, creation_base=self.data_dir):
            pass
        with tempfile.TemporaryDirectory(dir=temp) as work:
            stage = objects.Staging(Path(work), blocked if args.path != "-" else (), data_dir=self.data_dir)
            if args.path == "-":
                stage.collect(args.name, sys.stdin.buffer)
            else:
                with objects.directory_fd(input_path.parent) as fd:
                    stage.visit(fd, input_path.name, input_path.name, root=True)
            manifest = stage.manifest()
            request = dict(
                format=1,
                id=args.id,
                base=args.base,
                project=project,
                project_arg=args.project,
                task=args.task,
                title=args.title,
                type=args.type,
                repo=args.repo_project,
                commit=args.commit,
                entry=args.entry_path,
                uses=sorted(uses),
                files=manifest,
            )
            fingerprint = digest(request)

            def check():
                if getattr(args, "project_path", None):
                    try:
                        self.api.projects.ensure_project_context(self.conn, args.project_path, expected_id=project)
                    except self.api.MemoryError as exc:
                        raise ArtifactError(
                            "project_mismatch", "Checkout no longer identifies the publication project"
                        ) from exc
                existing = self.publication(args.request_id)
                if existing:
                    if selected_project is not None and existing["project_id"] != selected_project:
                        raise ArtifactError("not_found", "Publication receipt not found")
                    # A concurrent publication may have inferred its project before membership changed.
                    expected = fingerprint if existing["project_id"] == project else digest(
                        dict(request, project=existing["project_id"])
                    )
                    if existing["digest"] != expected:
                        raise ArtifactError(
                            "request_conflict", "Request key already identifies different input"
                        )
                    return existing
                if selected_project is None and inferred_project(self.conn, entity, args.task) != project:
                    raise ArtifactError("project_mismatch", "The inferred publication project has changed")
                if args.task:
                    artifact_task_uses.require_task(self.conn, args.task, project)
                head = self.conn.execute(
                    """SELECT v.version_uid,e.title,c.artifact_type FROM artifact_versions v
                    JOIN entities e ON e.id=v.entity_id JOIN artifact_catalog c USING(entity_id)
                    WHERE v.entity_id=? ORDER BY v.version DESC LIMIT 1""",
                    (entity,),
                ).fetchone()
                if head and project not in projects(self.conn, entity):
                    raise ArtifactError("project_mismatch", "First link the artifact to this project")
                if not head and self.conn.execute("SELECT 1 FROM entities WHERE id=?", (entity,)).fetchone():
                    raise ArtifactError("version_conflict", "Entity ID is already in use")
                actual = head["version_uid"] if head else "0"
                if actual != args.base:
                    raise ArtifactError(
                        "version_conflict", "The artifact head has changed", expected=args.base, actual=actual
                    )
                if not head and not (args.title and args.type):
                    raise ArtifactError(
                        "invalid_reference", "Creating an artifact requires --title and --type"
                    )
                if head and (
                    (args.title and args.title != head["title"])
                    or (args.type and args.type != head["artifact_type"])
                ):
                    raise ArtifactError(
                        "invalid_reference", "Publication metadata conflicts with the existing artifact"
                    )
                if args.entry_path and args.entry_path not in stage:
                    raise ArtifactError("invalid_reference", "Entry path is absent from the manifest")
                for path, uri in uses:
                    if path not in stage:
                        raise ArtifactError(
                            "invalid_reference", "Dependency source is absent from the manifest"
                        )
                    self.lookup(uri, unrestricted=True)
                return None

            with self.api.transaction(self.conn, write=False):
                existing = check()
                if not existing and args.repo_project:
                    repo_path = self.api.require_project(self.conn, args.repo_project)["repo_path"]
            if not existing:
                if args.repo_project:
                    measured = measured_repository(repo_path, args.commit)
                stage.install(self.root)
                with self.api.transaction(self.conn):
                    existing = check()
                    if not existing:
                        if args.repo_project:
                            current_path = self.api.require_project(self.conn, args.repo_project)["repo_path"]
                            recheck_measured_repository(current_path, measured, args.commit)
                        self.publish(args, entity, project, fingerprint, manifest, uses)
            version = self.publication(args.request_id)
            receipt = self.receipt(version, "replayed" if existing else "created")
            scope_key, _ = self.cursor(args, [self.uri(version), "files"], section="files")
            return self.page(receipt, "files", self.file_rows(version), args, scope_key, allow_empty=True)

    def publish(self, args, entity, project, fingerprint, manifest, uses):
        uid = str(uuid.uuid4())
        head = self.conn.execute(
            "SELECT max(version) FROM artifact_versions WHERE entity_id=?", (entity,)
        ).fetchone()[0]
        if not head:
            self.api.graph.put(
                self.conn,
                dict(
                    id=entity,
                    kind="artifact",
                    title=args.title,
                    summary="Artifact: " + args.type,
                    sources=[dict(type="artifact", reference=objects.address(self.uid, entity, uid))],
                    knowledge_state="confirmed",
                ),
                "entity",
                self.api,
                publishing=True,
            )
            self.conn.execute("INSERT INTO artifact_catalog VALUES (?,?)", (entity, args.type))
            self.conn.execute("INSERT INTO artifact_projects VALUES (?,?)", (entity, project))
        self.conn.execute(
            """INSERT INTO artifact_versions
            (entity_id,version,version_uid,parent_uid,request_id,digest,project_id,entry_path,repo_project,commit_oid,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                entity,
                (head or 0) + 1,
                uid,
                args.base if head else None,
                args.request_id,
                fingerprint,
                project,
                args.entry_path,
                args.repo_project,
                args.commit,
                self.api.now(),
            ),
        )
        for path, mime, size, sha in manifest:
            self.conn.execute("INSERT OR IGNORE INTO artifact_blobs VALUES (?,?)", (sha, size))
            self.conn.execute("INSERT INTO artifact_files VALUES (?,?,?,?,?)", (entity, uid, path, sha, mime))
        if args.task:
            self.conn.execute(
                "INSERT INTO artifact_tasks VALUES (?,?,?,?, 'produced')", (entity, uid, project, args.task)
            )
        for src, uri in uses:
            self.conn.execute(
                "INSERT INTO artifact_file_links VALUES (?,?,?,'uses',?,?,?)",
                (entity, uid, src, *objects.parse(uri, self.uid)),
            )
        from . import source_anchors

        was_dirty = source_anchors.entity_dirty_state(self.conn, entity) if head else "write"
        self.conn.execute("UPDATE artifact_versions SET closed=1 WHERE version_uid=?", (uid,))
        source_anchors.refresh_artifact_publication(self.conn, entity, manifest, prior_dirty=was_dirty)
        self.lookup(objects.address(self.uid, entity, uid))


def _expand_use_uri(conn, uri, allowed_projects):
    for index, project in enumerate(allowed_projects):
        try:
            return artifact_shortlinks.expand(conn, uri, project=project)
        except ArtifactError as exc:
            if exc.code != "not_found" or index + 1 == len(allowed_projects):
                raise


def short_source(source):
    uri = source["reference"]
    return artifact_shortlinks.is_short(uri) and (source.get("type") == "artifact" or artifact_shortlinks.is_token(uri))


def artifact_source(source):
    return source["reference"].startswith("richi://artifact/") or short_source(source)


def _validated_source_uri(conn, source, settings, checked_project):
    uri = source["reference"]
    if source.get("type") != "artifact":
        raise ArtifactError("invalid_reference", "Expected source type artifact")
    if conn.execute("PRAGMA user_version").fetchone()[0] < 6:
        raise ArtifactError("migration_required", "Adding an artifact source requires schema 6; run richi migrate")
    if settings:
        from .artifact_workspace import registration

        registration(settings, conn)
    if short_source(source):
        uri = artifact_shortlinks.expand(conn, uri, project=checked_project)
    store = metadata(conn, "artifact_store_uuid")
    entity, uid, path = objects.parse(uri, store)
    if path is None:
        exists = conn.execute(
            "SELECT 1 FROM artifact_versions WHERE entity_id=? AND version_uid=? AND closed=1",
            (entity, uid),
        ).fetchone()
        if not exists or "sha256" in source:
            raise ArtifactError("invalid_reference", "Expected an existing version without a file hash")
    else:
        row = conn.execute(
            "SELECT sha256 FROM artifact_files WHERE entity_id=? AND version_uid=? AND path=?",
            (entity, uid, path),
        ).fetchone()
        if not row or source.get("sha256") != row[0]:
            raise ArtifactError("invalid_reference", "File source needs its matching catalog SHA-256")
    return objects.address(store, entity, uid, path)


def _matching_occurrences(previous, requested):
    """Assign each literal match once, reserving unchanged positions before moves."""
    matches = {i: i for i, (old, new) in enumerate(zip(previous, requested)) if old == new}
    available = [i for i in range(len(previous)) if i not in matches]
    for i, item in enumerate(requested):
        if i not in matches:
            for j in available:
                if previous[j] == item:
                    matches[i] = j
                    available.remove(j)
                    break
    return matches


def _retain_spellings(references, requests, replaying):
    # During replay the receipt fixes the order. An ordinary edit can explicitly
    # move two distinguishable historical spellings of the same citation.
    # Assign new canonical occurrences at the same time as old ones so retrying the
    # same edit cannot discover a new exact match and reorder the stored list.
    references = references + [requests[0][0]["reference"]] * max(0, len(requests) - len(references))
    matches = {} if replaying else _matching_occurrences(references, [original for _, original in requests])
    used = set(matches.values())
    remaining = iter(ref for i, ref in enumerate(references) if i not in used)
    for i, (source, _) in enumerate(requests):
        source["reference"] = references[matches[i]] if i in matches else next(remaining, source["reference"])


def validate_sources(conn, sources, old, settings=None, *, checked_project=None, replaying=False):
    """New citations use canonical addresses. Older receipts keep their accepted spelling."""
    previous = old["sources"] if old else []
    sources = list(sources)
    # A retained opaque token and a newly expanded alias can have identical input text.
    retained = _matching_occurrences(previous, sources)
    spellings = {}
    for prior in previous:
        ref = prior["reference"]
        if prior.get("type") == "artifact" and ref.startswith("richi://artifact/") and "%" in ref:
            identity = digest(dict(prior, reference=objects.uppercase_escapes(ref)))
            spellings.setdefault(identity, []).append(ref)

    requests = {}
    for index, source in enumerate(sources):
        if not artifact_source(source):
            continue
        original = source["reference"]
        if index in retained:
            if source.get("type") != "artifact" or not original.startswith("richi://artifact/") or "%" not in original:
                continue  # Historical opaque references retain their original meaning.
            canonical = objects.uppercase_escapes(original)
        else:
            canonical = _validated_source_uri(conn, source, settings, checked_project)
        source["reference"] = canonical
        if spellings and "%" in canonical:
            identity = digest(source)
            if identity in spellings:
                requests.setdefault(identity, []).append((source, original))
    for identity, group in requests.items():
        _retain_spellings(spellings[identity], group, replaying)
