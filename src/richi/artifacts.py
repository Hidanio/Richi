"""Workspace-scoped publication and reads of immutable artifact versions."""

import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import uuid

from . import artifact_objects as objects, output
from .artifact_workspace import ArtifactError, metadata, store_root


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def projects(conn, entity):
    return [
        r[0]
        for r in conn.execute(
            "SELECT project_id FROM artifact_projects WHERE entity_id=? ORDER BY project_id", (entity,)
        )
    ]


def require_task(conn, task, project):
    if not conn.execute(
        """SELECT 1 FROM entry_projects p JOIN entries e ON e.id=p.entry_id
        WHERE e.id=? AND e.kind='task' AND p.project_id=?""",
        (task, project),
    ).fetchone():
        raise ArtifactError("project_mismatch", "Task does not belong to the selected project")


class Catalog:
    def __init__(self, conn, record, project, api):
        self.conn = conn
        self.uid = record["uuid"]
        self.root = store_root(record)
        self.project = project
        self.api = api
        self.generation = metadata(conn, "artifact_generation")

    def lookup(self, uri, *, unrestricted=False):
        entity, uid, path = objects.parse(uri, self.uid)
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
        return not self.project or self.project in projects(self.conn, entity)

    def publication(self, key):
        return self.conn.execute(
            "SELECT * FROM artifact_versions WHERE request_id=? AND closed=1", (key,)
        ).fetchone()

    def receipt(self, version, status):
        if not version or (self.project and version["project_id"] != self.project):
            raise ArtifactError("not_found", "Publication receipt not found")
        n, size = self.conn.execute(
            """SELECT count(*),sum(size_bytes) FROM artifact_files JOIN artifact_blobs USING(sha256)
            WHERE version_uid=?""",
            (version["version_uid"],),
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

    def files(self, version):
        for row in self.conn.execute(
            """SELECT path,mime,sha256,size_bytes FROM artifact_files JOIN artifact_blobs USING(sha256)
            WHERE version_uid=? ORDER BY path""",
            (version["version_uid"],),
        ):
            yield dict(row, uri=self.uri(version, row["path"]))

    @staticmethod
    def bounded(result, args):
        required = len(output.rendered(result))
        if required > args.max_chars:
            raise ArtifactError("budget_too_small", "Increase --max-chars", required_chars=required)
        return result

    def page(self, result, section, rows, args, scope, *, allow_empty=False):
        scope_key = digest([self.uid, self.generation, self.project, scope])
        after = getattr(args, "after", None)
        if after and (len(after) != 129 or not after.startswith(scope_key + ".")):
            raise ArtifactError("invalid_cursor", "Cursor does not match this catalog query")
        limit, maximum = getattr(args, "limit", 50), args.max_chars
        page = []
        result.update({section: page, "has_more": False, "next_after": None})
        previous = None
        rows = iter(rows)
        waiting = bool(after)
        for row in rows:
            key = digest(
                row.get("uri")
                or row.get("version_uri")
                or row.get("matched_version_uri")
                or row.get("source_uri")
                or row["target_uri"]
            )
            if section == "rows" and not args.all_versions:
                key = digest(row["artifact_id"])
            token = scope_key + "." + key
            if waiting:
                waiting = after != token
                continue
            page.append(row)
            result.update(has_more=True, next_after=token)
            length = len(output.rendered(result))
            if len(page) > limit or length > maximum:
                # The final row needs no continuation token.
                if len(page) <= limit and next(rows, None) is None:
                    result.update(has_more=False, next_after=None)
                    length = len(output.rendered(result))
                    if length <= maximum:
                        return result
                page.pop()
                if not page and not allow_empty:
                    raise ArtifactError("budget_too_small", "Increase --max-chars", required_chars=length)
                result.update(has_more=True, next_after=previous)
                return result
            previous = token
        if waiting:
            raise ArtifactError("invalid_cursor", "Cursor does not identify a result")
        result.update(has_more=False, next_after=None)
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
        )
        if file:
            result["file"] = dict(file, uri=self.uri(version, file["path"]))
            if not section:
                result["read_more"] = [
                    {"args": ["artifact", "show", result["file"]["uri"], "--section", direction]}
                    for direction in ("incoming", "outgoing")
                ]
                return self.bounded(result, args)
            if section not in {"incoming", "outgoing"}:
                raise ArtifactError("invalid_reference", "File sections are incoming and outgoing")
            rows = self.relations(version, file["path"], section)
        elif section == "files":
            rows = self.files(version)
        elif section == "versions":
            rows = (
                dict(
                    version=r["version"],
                    version_uid=r["version_uid"],
                    version_uri=self.uri(r),
                    parent_uid=r["parent_uid"],
                )
                for r in self.conn.execute(
                    "SELECT * FROM artifact_versions WHERE entity_id=? AND closed=1 ORDER BY version",
                    (version["entity_id"],),
                )
            )
        else:
            raise ArtifactError("invalid_reference", "Version sections are files and versions")
        return self.page(
            result, section, rows, args, [self.uri(version, file["path"] if file else None), section]
        )

    def relations(self, version, path, direction):
        near, far = ("src", "dst") if direction == "outgoing" else ("dst", "src")
        sql = """SELECT f.entity_id,f.version_uid,f.path,f.sha256 FROM artifact_file_links l JOIN artifact_files f
            ON (f.entity_id,f.version_uid,f.path)=(l.{far}_id,l.{far}_version_uid,l.{far}_path)
            WHERE (l.{near}_id,l.{near}_version_uid,l.{near}_path)=(?,?,?) ORDER BY f.entity_id,f.version_uid,f.path"""
        for row in self.conn.execute(
            sql.format(near=near, far=far), (version["entity_id"], version["version_uid"], path)
        ):
            visible = self.visible(row["entity_id"])
            if not visible and direction == "incoming":
                continue
            field = "source_uri" if direction == "incoming" else "target_uri"
            link = {"relation": "uses", field: self.uri(row, row["path"])}
            if visible:
                link["sha256"] = row["sha256"]
            else:
                link["external_project"] = True
            yield link

    def listing(self, args):
        project = self.project or args.project
        if args.role and not args.task:
            raise ArtifactError("invalid_reference", "--role requires --task")
        filters = dict(
            project=project, task=args.task, role=args.role, kind=args.type, id=args.id, all=args.all_versions
        )
        sql = """WITH matched AS (
            SELECT v.*,e.title,c.artifact_type,
            row_number() OVER (PARTITION BY v.entity_id ORDER BY v.version DESC) AS ranking
            FROM artifact_versions v JOIN artifact_catalog c USING(entity_id) JOIN entities e ON e.id=v.entity_id
            WHERE v.closed=1 AND (:id IS NULL OR v.entity_id='artifact:'||:id)
            AND (:kind IS NULL OR c.artifact_type=:kind)
            AND (:project IS NULL OR EXISTS(SELECT 1 FROM artifact_projects p WHERE p.entity_id=v.entity_id AND p.project_id=:project))
            AND (:task IS NULL OR EXISTS(SELECT 1 FROM artifact_tasks t WHERE t.version_uid=v.version_uid AND t.task_id=:task
                AND (:project IS NULL OR t.project_id=:project) AND (:role IS NULL OR t.role=:role))))
            SELECT *, (SELECT version_uid FROM artifact_versions h WHERE h.entity_id=m.entity_id AND h.closed=1
                       ORDER BY version DESC LIMIT 1) head FROM matched m WHERE ranking=1 OR :all ORDER BY entity_id,version"""
        rows = (
            dict(
                artifact_id=r["entity_id"][9:],
                title=r["title"],
                artifact_type=r["artifact_type"],
                matched_version_uri=self.uri(r),
                latest_version_uri=objects.address(self.uid, r["entity_id"], r["head"]),
            )
            for r in self.conn.execute(sql, filters)
        )
        return self.page({"status": "ok"}, "rows", rows, args, ["list", filters])

    def link(self, args):
        self.api.require_project(self.conn, args.project)
        if args.task or args.role or args.target.startswith("richi:"):
            if not (args.task and args.role == "used"):
                raise ArtifactError("invalid_reference", "Link an exact version with --task and --role used")
            version, file = self.lookup(args.target)
            if file or args.project not in projects(self.conn, version["entity_id"]):
                raise ArtifactError(
                    "project_mismatch", "Expected a version belonging to the selected project"
                )
            require_task(self.conn, args.task, args.project)
            result = self.conn.execute(
                "INSERT OR IGNORE INTO artifact_tasks VALUES (?,?,?,?, 'used')",
                (version["entity_id"], version["version_uid"], args.project, args.task),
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
            or (args.title is not None and not 1 <= len(args.title.strip()) <= 512)
            or (args.type is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.type))
        ):
            raise ArtifactError("invalid_reference", "Invalid publication metadata")
        if bool(args.repo_project) != bool(args.commit) or (
            args.commit and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", args.commit)
        ):
            raise ArtifactError(
                "invalid_reference", "Use a repository project and its full hexadecimal commit ID together"
            )
        if args.entry_path is not None:
            objects.relative(args.entry_path)
        entity = "artifact:" + args.id
        saved = self.publication(args.request_id)
        project = args.project or self.project
        if saved:
            if project and saved["project_id"] != project:
                raise ArtifactError("not_found", "Publication receipt not found")
            project = saved["project_id"]
        if not project:
            possible = (
                sorted(
                    r[0]
                    for r in self.conn.execute(
                        "SELECT project_id FROM entry_projects WHERE entry_id=?", (args.task,)
                    )
                )
                if args.task
                else projects(self.conn, entity)
            )
            if len(possible) != 1:
                raise ArtifactError("project_mismatch", "Specify one project for the publication")
            project = possible[0]
        self.api.require_project(self.conn, project)
        memberships = projects(self.conn, entity)
        if saved is None and memberships and project not in memberships:
            raise ArtifactError("project_mismatch", "First link this artifact to the publication project")
        uses = set()
        for source, uri in args.uses:
            target, uid, path = objects.parse(uri, self.uid)
            if path is None:
                raise ArtifactError("invalid_reference", "A uses dependency needs a file URI")
            uses.add((objects.relative(source), objects.address(self.uid, target, uid, path)))
        if len(uses) > 1000:
            raise ArtifactError("limit_exceeded", "Too many file dependencies")
        if args.path == "-":
            if not args.name:
                raise ArtifactError("invalid_path", "Stdin requires --name")
            objects.relative(args.name)
        else:
            if args.name:
                raise ArtifactError("invalid_path", "--name is for stdin")
            input_path = objects.fullpath(args.path)
            if any(p == input_path or p in input_path.parents or input_path in p.parents for p in blocked):
                raise ArtifactError("invalid_path", "Input intersects a managed workspace path")
        temp = self.root / "tmp"
        with objects.directory_fd(temp, create=True):
            pass
        with tempfile.TemporaryDirectory(dir=temp) as work:
            stage = objects.Staging(Path(work))
            if args.path == "-":
                stage.collect(args.name, sys.stdin.buffer)
            else:
                with objects.directory_fd(input_path.parent) as fd:
                    stage.visit(fd, input_path.name, input_path.name, root=True)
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
                files=[[p, *stage.files[p][:3]] for p in sorted(stage.files)],
            )
            fingerprint = digest(request)

            def check():
                existing = self.publication(args.request_id)
                if existing:
                    if existing["project_id"] != project:
                        raise ArtifactError("not_found", "Publication receipt not found")
                    if existing["digest"] != fingerprint:
                        raise ArtifactError(
                            "request_conflict", "Request key already identifies different input"
                        )
                    return existing
                if args.task:
                    require_task(self.conn, args.task, project)
                if args.repo_project:
                    self.api.require_project(self.conn, args.repo_project)
                head = self.conn.execute(
                    """SELECT v.version_uid,e.title,c.artifact_type FROM artifact_versions v
                    JOIN entities e ON e.id=v.entity_id JOIN artifact_catalog c USING(entity_id)
                    WHERE v.entity_id=? ORDER BY v.version DESC LIMIT 1""",
                    (entity,),
                ).fetchone()
                if head and project not in projects(self.conn, entity):
                    raise ArtifactError("project_mismatch", "First link the artifact to this project")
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
                if args.entry_path and args.entry_path not in stage.files:
                    raise ArtifactError("invalid_reference", "Entry path is absent from the manifest")
                for path, uri in uses:
                    if path not in stage.files:
                        raise ArtifactError(
                            "invalid_reference", "Dependency source is absent from the manifest"
                        )
                    self.lookup(uri, unrestricted=True)
                return None

            with self.api.transaction(self.conn, write=False):
                existing = check()
            if not existing:
                if args.repo_project:
                    from . import git_sources, git_evidence

                    repo = git_sources._repository(self.conn, args.repo_project, None, self.api)
                    if git_evidence._resolve(repo, args.commit) != args.commit:
                        raise ArtifactError(
                            "invalid_reference", "Measured commit does not match the supplied OID"
                        )
                stage.install(self.root)
                with self.api.transaction(self.conn):
                    existing = check()
                    if not existing:
                        self.publish(args, entity, project, fingerprint, stage, uses)
            version = self.publication(args.request_id)
            receipt = self.receipt(version, "replayed" if existing else "created")
            return self.page(
                receipt, "files", self.files(version), args, [self.uri(version), "files"], allow_empty=True
            )

    def publish(self, args, entity, project, fingerprint, stage, uses):
        uid = str(uuid.uuid4())
        head = self.conn.execute(
            "SELECT max(version) FROM artifact_versions WHERE entity_id=?", (entity,)
        ).fetchone()[0]
        if not head:
            if self.conn.execute("SELECT 1 FROM entities WHERE id=?", (entity,)).fetchone():
                raise ArtifactError("version_conflict", "Entity ID is already in use")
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
        for path, (mime, size, sha, _) in stage.files.items():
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
        self.conn.execute("UPDATE artifact_versions SET closed=1 WHERE version_uid=?", (uid,))
        self.lookup(objects.address(self.uid, entity, uid))


def validate_sources(conn, sources, old, settings=None):
    """Unchanged historical source payloads retain their original interpretation."""
    for source in sources:
        uri = source["reference"]
        if not (source.get("type") == "artifact" or uri.startswith("richi://artifact/")):
            continue
        if old and source in old["sources"]:
            continue
        if conn.execute("PRAGMA user_version").fetchone()[0] < 4:
            raise ArtifactError("migration_required", "Adding an artifact source requires schema 4")
        if settings:
            from .artifact_workspace import registration

            registration(settings, conn)
        entity, uid, path = objects.parse(uri, metadata(conn, "artifact_store_uuid"))
        if source.get("type") != "artifact":
            raise ArtifactError("invalid_reference", "Expected source type artifact")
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
