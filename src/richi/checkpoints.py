"""An append-only decision trail per project and task, inside the caller's transaction."""

import json

from .errors import MemoryError

PREFIX = "checkpoint:v1:"
POINTS = PREFIX + "point:"
STATUSES = {"proposed", "accepted", "rejected", "in_progress", "done", "inconclusive", "invalid"}
OPTIONAL_TEXT = {"next_step", "revisit_when", "reopen_reason"}
FIELDS = OPTIONAL_TEXT | {"id", "base", "topic", "stage", "status", "summary", "why", "by",
                          "sources", "experiment", "conditions", "depends_on"}
MAX_CHARS = 6000


class CheckpointConflict(MemoryError):
    code = "conflict"


def sources(conn):
    """Include Git snapshots used only by historical checkpoints in the backup."""
    for (raw,) in conn.execute("SELECT value FROM metadata WHERE key>=? AND key<?",
                               (POINTS, POINTS[:-1] + ";")):
        yield from json.loads(raw)["sources"]


def _entry(conn, project, entry_id, kind=None):
    row = conn.execute(
        "SELECT e.kind, e.updated_at, e.knowledge_state FROM entry_projects p "
        "JOIN entries e ON e.id=p.entry_id WHERE p.project_id=? AND p.entry_id=?",
        (project, entry_id),
    ).fetchone()
    if not row or (kind and row[0] != kind):
        raise MemoryError("Expected {} in project {}: {}".format(kind or "entry", project, entry_id))
    return row


def _conditions(values):
    if not isinstance(values, dict):
        raise MemoryError("conditions must be an object with string values")
    for key, value in values.items():
        if not isinstance(key, str) or not key.strip() or "=" in key or any(ord(c) < 32 for c in key):
            raise MemoryError("Condition names must be nonempty and contain no '=' or control character")
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise MemoryError("A condition must have a nonempty string value")
    return values


def _validate(conn, project, obj, settings, api):
    from . import artifacts, git_evidence
    api.fields(obj, FIELDS)
    if "base" not in obj:
        raise MemoryError("Supply base: null for a new topic, or the current checkpoint ID")
    if len(api.dumps(obj)) > MAX_CHARS:
        raise MemoryError("Checkpoint exceeds 6000 characters. Link to the supporting material instead.")
    point = dict(obj)
    for field in ("id", "topic", "stage", "by"):
        api.identifier(point.get(field), field)
    if point["base"] is not None:
        api.identifier(point["base"], "base")
    for field in ("summary", "why", *sorted(OPTIONAL_TEXT.intersection(point))):
        api.string(point.get(field), field)
    api.enum(point.get("status"), "status", STATUSES)
    if "experiment" in point:
        api.identifier(point["experiment"], "experiment")
    _conditions(point.get("conditions", {}))
    deps = api.string_list(point.get("depends_on", []), "depends_on")
    if len(point.get("depends_on", [])) != len(deps):
        raise MemoryError("Duplicate dependency in depends_on")
    for dependency in deps:
        api.identifier(dependency, "depends_on")
    point["sources"] = api.sources(point.get("sources"))
    if not point["sources"]:
        raise MemoryError("A checkpoint needs at least one source")
    artifacts.validate_sources(conn, point["sources"], None, settings, checked_project=project)
    if len(api.dumps(point)) > MAX_CHARS:
        raise MemoryError("Checkpoint exceeds 6000 characters after expanding its artifact links")
    for source in point["sources"]:
        if source.get("git", {}).get("mode") == "worktree":
            # Backup must be able to copy the bytes even after this decision is replaced.
            if settings is None:
                raise MemoryError("Working-tree evidence requires a workspace snapshot")
            try:
                git_evidence._snapshot(source, git_evidence.snapshot_directory(settings.database))
            except git_evidence.GitEvidenceError as exc:
                raise MemoryError(str(exc)) from exc
        if source.get("type") == "artifact":
            uri = source["reference"]
            entity, _, _ = artifacts.objects.parse(uri, artifacts.metadata(conn, "artifact_store_uuid"))
            if not conn.execute("SELECT 1 FROM artifact_projects WHERE entity_id=? AND project_id=?",
                                (entity, project)).fetchone():
                raise MemoryError("Checkpoint artifact is outside the task project")
    return point


def _evidence(conn, project, point):
    """Pin local observations to the entry revision seen at the time of this decision."""
    revisions = {}
    if "experiment" in point:
        experiment = point["experiment"]
        revisions[experiment] = _entry(conn, project, experiment, "experiment")[1]
    for source in point["sources"]:
        if source["reference"].startswith("entry:"):
            entry_id = source["reference"][6:]
            revisions[entry_id] = _entry(conn, project, entry_id)[1]
    return revisions


def _value(conn, key):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _page(conn, prefix, limit, offset=0):
    # Every prefix ends in ':'. Binary key ranges work even for IDs containing GLOB syntax.
    return [row[0] for row in conn.execute(
        "SELECT value FROM metadata WHERE key>=? AND key<? ORDER BY key DESC LIMIT ? OFFSET ?",
        (prefix, prefix[:-1] + ";", limit, offset),
    )]


def retain_task(conn, old, record):
    """Keep the original project and task addresses of every existing journal readable."""
    if not old or old["kind"] != "task":
        return
    for project in old["project_ids"]:
        if record["kind"] == "task" and project in record["project_ids"]:
            continue
        if _Journal(conn, old["id"], project).ids(True, None, 1, 0):
            raise MemoryError("A task with checkpoints must retain its kind and project " + project)


class _Journal:
    def __init__(self, conn, task_id, project):
        self.conn = conn
        self.project = project
        _, self.task_revision, self.task_state = _entry(conn, project, task_id, "task")
        # Encode the tuple, since both fields may themselves contain ':'.
        scope = json.dumps([project, task_id], separators=(",", ":")) + ":"
        self.data = POINTS + scope
        self.index = PREFIX + "index:" + scope
        self.cache = {}
        self.heads = {}
        self.evidence = {}

    def head(self, topic):
        if topic not in self.heads:
            self.heads[topic] = _value(self.conn, self.index + "head:" + topic)
        return self.heads[topic]

    def get(self, identity):
        if identity not in self.cache:
            raw = _value(self.conn, self.data + identity)
            if raw is None:
                raise MemoryError("Unknown checkpoint in this task and project: " + identity)
            self.cache[identity] = json.loads(raw)
        return self.cache[identity]

    def stream(self, topic):
        return self.index + ("history:" if topic is None else "topic:" + json.dumps(topic) + ":")

    def ids(self, history, topic, limit, offset):
        if topic is not None and not history:
            head = self.head(topic)
            return [head] if head and not offset else []
        prefix = self.stream(topic) if history else self.index + "current:"
        return _page(self.conn, prefix, limit, offset)

    def changes(self, item):
        """Check only the evidence this conclusion used, including indirect dependencies."""
        if self.task_state == "superseded":
            yield "task_superseded"
        pending = [item["id"]]
        seen = set()
        while pending:
            identity = pending.pop()
            if identity in seen:
                continue
            if len(seen) >= 512:
                yield "dependency_check_incomplete"
                break
            seen.add(identity)
            point = self.get(identity)
            if identity != item["id"] and self.head(point["topic"]) != identity:
                yield "checkpoint_replaced:" + identity
                continue
            for entry_id, expected in point["evidence_revisions"].items():
                kind = "experiment" if entry_id == point.get("experiment") else None
                key = (entry_id, kind)
                if key not in self.evidence:
                    try:
                        self.evidence[key] = _entry(self.conn, self.project, entry_id, kind)
                    except MemoryError:
                        self.evidence[key] = None
                if self.evidence[key] is None:
                    yield "entry_unavailable:" + entry_id
                    continue
                _, revision, state = self.evidence[key]
                if revision != expected or state == "superseded":
                    yield "entry_changed:" + entry_id
            pending.extend(point.get("depends_on", ()))

    def view(self, identity):
        point = self.get(identity)
        reasons = set()
        for reason in self.changes(point):
            if len(reasons) >= 8 and reason not in reasons:
                reasons.add("dependency_check_incomplete")
                break
            reasons.add(reason)
        return dict(point, current=self.head(point["topic"]) == identity,
                    needs_recheck=bool(reasons), recheck_reasons=sorted(reasons))

    def append(self, point, api):
        identity, topic = point["id"], point["topic"]
        if _value(self.conn, self.data + identity) is not None:
            old = self.get(identity)
            if point != {k: v for k, v in old.items() if k in FIELDS}:
                raise CheckpointConflict("Checkpoint ID already used with a different payload: " + identity)
            return dict(id=identity, topic=topic, status="replayed", created_at=old["created_at"])

        head = self.head(topic)
        if point["base"] != head:
            raise CheckpointConflict("Checkpoint conflict for {}. Read the current topic before updating "
                                     "(current base: {}).".format(topic, api.dumps(head)))
        for dependency in point.get("depends_on", ()):
            parent = self.get(dependency)
            if parent["topic"] == topic or self.head(parent["topic"]) != dependency:
                raise MemoryError("Use base for the same topic and depend on current checkpoints of other topics")

        previous = _page(self.conn, self.stream(None), 1)
        stamp = api.next_updated_at(self.get(previous[0])["created_at"] if previous else None)
        saved = dict(point, created_at=stamp, task_updated_at=self.task_revision,
                     evidence_revisions=_evidence(self.conn, self.project, point))
        if head:
            self.conn.execute("DELETE FROM metadata WHERE key=?",
                              (self.index + "current:" + self.get(head)["created_at"],))
        self.conn.executemany("INSERT INTO metadata(key,value) VALUES (?,?)", [
            (self.data + identity, api.dumps(saved)),
            (self.stream(None) + stamp, identity),
            (self.stream(topic) + stamp, identity),
            (self.index + "current:" + stamp, identity),
        ])
        self.conn.execute("INSERT INTO metadata(key,value) VALUES (?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (self.index + "head:" + topic, identity))
        self.heads[topic] = identity
        return dict(id=identity, topic=topic, status="created", created_at=stamp)


def put(conn, task_id, project, obj, api, settings=None):
    """Append one checkpoint under the write lock held by the command."""
    journal = _Journal(conn, task_id, project)
    return journal.append(_validate(conn, project, obj, settings, api), api)


def list_points(conn, task_id, project, *, history=False, topic=None, limit=20, offset=0):
    journal = _Journal(conn, task_id, project)
    identities = journal.ids(history, topic, limit + 1, offset)
    more = len(identities) > limit
    return dict(task=task_id, project=project, items=[journal.view(i) for i in identities[:limit]],
                has_more=more, next_offset=offset + limit if more else None)


def preview(conn, task_id, project, *, limit=3):
    """Keep decisions and reasons together, with an exact pointer to the full record."""
    page = list_points(conn, task_id, project, limit=limit)
    if not page["items"]:
        return None
    keys = ("id", "topic", "stage", "status", "summary", "why", "by", "created_at", "experiment",
            "next_step", "revisit_when", "reopen_reason", "needs_recheck")
    items = []
    for point in page["items"]:
        item = {k: point[k] for k in keys if k in point}
        source = point["sources"][0]
        item["source"] = {k: source[k] for k in ("reference", "locator", "revision", "sha256") if k in source}
        items.append(item)
    return dict(task=task_id, project=project, items=items, has_more=page["has_more"])


def _advice(point, proposed, changes):
    if not point:
        return "no_record"
    if point["needs_recheck"]:
        return "review"
    if point["status"] == "in_progress":
        return "resume"
    if point["status"] == "invalid":
        return "repeat_invalid"
    if not proposed or not point.get("conditions"):
        return "review"
    if changes:
        return "compare_changes"
    if point["status"] in {"done", "accepted", "rejected"}:
        return "reuse"
    return "review"


def check(conn, task_id, project, topic, proposed):
    """Compare recorded inputs. Advice never grants permission to repeat an action."""
    _conditions(proposed)
    items = list_points(conn, task_id, project, topic=topic, limit=1)["items"]
    point = items[0] if items else None
    recorded = point.get("conditions", {}) if point else {}
    changes = {key: dict(previous=recorded.get(key), proposed=proposed.get(key))
               for key in sorted(set(recorded) | set(proposed)) if recorded.get(key) != proposed.get(key)}
    return dict(task=task_id, project=project, topic=topic, checkpoint=point, changes=changes,
                action=_advice(point, proposed, changes))


def run(conn, args, checked_project, items, settings, api):
    project = args.project if args.project is not None else checked_project
    if not project:
        raise api.usage("Supply --project or global --project-path", "richi help checkpoint " + args.action)
    api.identifier(project, "project")
    api.identifier(args.task, "task")
    if getattr(args, "topic", None) is not None:
        api.identifier(args.topic, "topic")
    if args.action == "put":
        return {"results": [put(conn, args.task, project, item, api, settings) for item in items]}
    if args.action == "list":
        return list_points(conn, args.task, project, history=args.history, topic=args.topic,
                           limit=args.limit, offset=args.offset)
    proposed = {}
    for pair in args.condition:
        key, sep, value = pair.partition("=")
        if not sep or key in proposed:
            raise api.usage("Use one --condition KEY=VALUE per distinct key", "richi help checkpoint check")
        proposed[key] = value
    return check(conn, args.task, project, args.topic, proposed)
