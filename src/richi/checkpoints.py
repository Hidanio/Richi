"""An append-only decision trail per project and task, inside the caller's transaction."""

from collections import deque
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import time

from .checkpoint_data import analysis
from .checkpoint_data.index import (INDEX, MAX_CHARS, POINTS, PREFIX, STATUSES, UNFINISHED_STATUSES,
                                    current_points, scope_key, validate_store)
from .entity_scope import entity_projects
from .errors import MemoryError

OPTIONAL_TEXT = {"next_step", "revisit_when", "reopen_reason"}
FIELDS = OPTIONAL_TEXT | {"id", "base", "branch_from", "topic", "stage", "status", "summary", "why", "by",
                          "sources", "experiment", "cleanup_experiment", "conditions", "depends_on"}
MAX_TASK_TOPICS = 1000
LANGUAGES = ("en", "ru")
_SETTLED_STATUSES = {"accepted", "rejected", "done"}
_REPORT_FAILED_LIMIT = 50
_REPORT_HISTORY_ROWS_LIMIT = 100


class CheckpointConflict(MemoryError):
    code = "conflict"


def sources(conn):
    """Include Git snapshots used only by historical checkpoints in the backup."""
    for (raw,) in conn.execute("SELECT value FROM metadata WHERE key>=? AND key<?",
                               (POINTS, POINTS[:-1] + ";")):
        if not isinstance(raw, str):
            raise MemoryError("Malformed checkpoint metadata")
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise MemoryError("Malformed checkpoint metadata") from exc
        items = obj.get("sources") if isinstance(obj, dict) else None
        if not isinstance(items, list) or not all(isinstance(s, dict) for s in items):
            raise MemoryError("Malformed checkpoint metadata")
        yield from items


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


def _validate(journal, obj, settings, api, *, existing=None, confirming=None):
    from . import artifacts, cleanup, git_evidence
    conn, project = journal.conn, journal.project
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
        # Inherit from the exact base so a retry still matches after the topic moves on.
        base = journal.find(point["base"])
        if base and "branch_from" in base:
            point.setdefault("branch_from", base["branch_from"])
    if "branch_from" in point:
        api.identifier(point["branch_from"], "branch_from")
    for field in ("summary", "why", *sorted(OPTIONAL_TEXT.intersection(point))):
        api.string(point.get(field), field)
    api.enum(point.get("status"), "status", STATUSES)
    if "experiment" in point:
        api.identifier(point["experiment"], "experiment")
    if "cleanup_experiment" in point:
        # A restored journal can retain an experiment ID after its local receipt is gone.
        if existing is not None or (confirming and confirming.get("cleanup_experiment") == point["cleanup_experiment"]):
            cleanup.validate_experiment_id(point["cleanup_experiment"])
        else:
            cleanup.verify_experiment(settings, point["cleanup_experiment"], project)
    _conditions(point.get("conditions", {}))
    deps = api.string_list(point.get("depends_on", []), "depends_on")
    if len(point.get("depends_on", [])) != len(deps):
        raise MemoryError("Duplicate dependency in depends_on")
    for dependency in deps:
        api.identifier(dependency, "depends_on")
    try:
        point["sources"] = api.sources(point.get("sources"))
    except git_evidence.GitEvidenceError as exc:
        raise MemoryError(str(exc)) from exc
    if not point["sources"]:
        raise MemoryError("A checkpoint needs at least one source")
    if existing is not None:
        comparable_old = {k: v for k, v in existing.items() if k in FIELDS}
        if point == comparable_old:
            return point
        if any(artifacts.artifact_source(s) for s in point["sources"]):
            artifacts.validate_sources(conn, point["sources"], existing, settings,
                                       checked_project=project, replaying=True)
        return point
    artifacts.validate_sources(conn, point["sources"], None, settings, checked_project=project)
    if len(api.dumps(point)) > MAX_CHARS:
        raise MemoryError("Checkpoint exceeds 6000 characters after expanding links and branch information")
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


def _all_values(conn, prefix):
    return [row[0] for row in conn.execute(
        "SELECT value FROM metadata WHERE key>=? AND key<? ORDER BY key DESC",
        (prefix, prefix[:-1] + ";"),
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
        self.task_id = task_id
        _, self.task_revision, self.task_state = _entry(conn, project, task_id, "task")
        # Encode the tuple, since both fields may themselves contain ':'.
        scope = scope_key(project, task_id)
        self.data = POINTS + scope
        self.index = INDEX + scope
        self.cache = {}
        self.heads = {}
        self.heads_loaded = False
        self.all_loaded = False
        self.evidence = {}
        self.own_reasons = {}
        self.head_reasons = {}

    def load_heads(self):
        if not self.heads_loaded:
            prefix = self.index + "head:"
            for key, val in self.conn.execute(
                "SELECT key, value FROM metadata WHERE key>=? AND key<?",
                (prefix, prefix[:-1] + ";"),
            ):
                self.heads[key[len(prefix):]] = val
            self.heads_loaded = True

    def topics(self):
        self.load_heads()
        return sorted(t for t, cid in self.heads.items() if cid)

    def preload(self, *, history=False):
        self.load_heads()
        if history and not self.all_loaded:
            prefix = self.data
            for key, raw in self.conn.execute(
                "SELECT key, value FROM metadata WHERE key>=? AND key<?",
                (prefix, prefix[:-1] + ";"),
            ):
                self.cache[key[len(prefix):]] = json.loads(raw)
            self.all_loaded = True
            return
        if not self.all_loaded:
            missing = [cid for cid in set(self.heads.values()) if cid and cid not in self.cache]
            for start in range(0, len(missing), 400):
                chunk = missing[start:start + 400]
                keys = [self.data + cid for cid in chunk]
                marks = ",".join("?" for _ in keys)
                for key, raw in self.conn.execute(
                    "SELECT key, value FROM metadata WHERE key IN (" + marks + ")", keys
                ):
                    self.cache[key[len(self.data):]] = json.loads(raw)

    def head(self, topic):
        if topic not in self.heads and not self.heads_loaded:
            self.heads[topic] = _value(self.conn, self.index + "head:" + topic)
        return self.heads.get(topic)

    def find(self, identity):
        if identity in self.cache:
            return self.cache[identity]
        if self.all_loaded:
            return None
        raw = _value(self.conn, self.data + identity)
        if raw is None:
            return None
        self.cache[identity] = json.loads(raw)
        return self.cache[identity]

    def get(self, identity):
        found = self.find(identity)
        if found is None:
            raise MemoryError("Unknown checkpoint in this task and project: " + identity)
        return found

    def stream(self, topic):
        return self.index + ("history:" if topic is None else "topic:" + json.dumps(topic) + ":")

    def ids(self, history, topic, limit, offset):
        if topic is not None and not history:
            head = self.head(topic)
            return [head] if head and not offset else []
        prefix = self.stream(topic) if history else self.index + "current:"
        return _page(self.conn, prefix, limit, offset)

    def all_ids(self, *, history=True, topic=None):
        if topic is not None and not history:
            head = self.head(topic)
            return [head] if head else []
        prefix = self.stream(topic) if history else self.index + "current:"
        return _all_values(self.conn, prefix)

    def lineage(self, before_id, after_id):
        before = self.get(before_id)
        after = self.get(after_id)
        if before["topic"] != after["topic"]:
            return "separate_topics"
        if before_id == after_id:
            return "identical"
        if after.get("base") == before_id:
            return "direct_revision"
        cursor = after.get("base")
        seen = {after_id}
        while cursor is not None and cursor not in seen:
            if cursor == before_id:
                return "ancestor"
            seen.add(cursor)
            cursor = self.get(cursor).get("base")
        cursor = before.get("base")
        seen = {before_id}
        while cursor is not None and cursor not in seen:
            if cursor == after_id:
                return "reverse_ancestor"
            seen.add(cursor)
            cursor = self.get(cursor).get("base")
        return "divergent"

    def _entry_reasons(self, identity):
        if identity in self.own_reasons:
            return self.own_reasons[identity]
        point = self.get(identity)
        reasons = []
        for entry_id, expected in point["evidence_revisions"].items():
            kind = "experiment" if entry_id == point.get("experiment") else None
            key = (entry_id, kind)
            if key not in self.evidence:
                try:
                    self.evidence[key] = _entry(self.conn, self.project, entry_id, kind)
                except MemoryError:
                    self.evidence[key] = None
            if self.evidence[key] is None:
                reasons.append("entry_unavailable:" + entry_id)
                continue
            _, revision, state = self.evidence[key]
            if revision != expected or state == "superseded":
                reasons.append("entry_changed:" + entry_id)
        result = tuple(reasons)
        self.own_reasons[identity] = result
        return result

    def changes(self, item):
        """Check only the evidence this conclusion used, including indirect dependencies."""
        root_id = item["id"]
        is_root_head = self.head(item["topic"]) == root_id
        if is_root_head and root_id in self.head_reasons:
            if self.task_state == "superseded":
                yield "task_superseded"
            yield from self.head_reasons[root_id]
            return
        if self.task_state == "superseded":
            yield "task_superseded"
        pending = [root_id]
        seen = set()
        collected = []
        while pending:
            identity = pending.pop()
            if identity in seen:
                continue
            seen.add(identity)
            point = self.get(identity)
            if identity != root_id and self.head(point["topic"]) != identity:
                collected.append("checkpoint_replaced:" + identity)
                continue
            if identity != root_id and point["status"] == "invalid":
                collected.append("dependency_invalid:" + identity)
                continue
            if identity != root_id and identity in self.head_reasons:
                collected.extend(self.head_reasons[identity])
                continue
            collected.extend(self._entry_reasons(identity))
            pending.extend(point.get("depends_on", ()))
        deduped = tuple(dict.fromkeys(collected))
        if is_root_head:
            self.head_reasons[root_id] = deduped
        yield from deduped

    def view(self, identity):
        point = self.get(identity)
        reasons = set()
        for reason in self.changes(point):
            if len(reasons) >= 8 and reason not in reasons:
                reasons.add("dependency_check_incomplete")
                break
            reasons.add(reason)
        view = dict(point, current=self.head(point["topic"]) == identity,
                    needs_recheck=bool(reasons), recheck_reasons=sorted(reasons))
        if reasons and view["current"]:
            review = self.confirmation_review(point)
            if review:
                view["confirmation_review"] = review
        return view

    def confirmation_review(self, point):
        """Describe the exact replacements confirm would pin in this snapshot."""
        deps = [self.head(self.get(cid)["topic"]) for cid in point.get("depends_on", ())]
        try:
            revisions = _evidence(self.conn, self.project, point)
        except MemoryError:
            return None  # The entry is unavailable. Confirmation will reject it.
        if deps == point.get("depends_on", []) and revisions == point["evidence_revisions"]:
            return None
        review = {"depends_on": deps, "evidence_revisions": revisions}
        scope = [self.project, self.task_id, point["id"], review]
        review["token"] = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
        return review

    def _check_dependencies(self, point):
        topic = point["topic"]
        deps = point.get("depends_on", ())
        for dependency in deps:
            parent = self.get(dependency)
            if parent["topic"] == topic or self.head(parent["topic"]) != dependency:
                raise MemoryError("Use base for the same topic and depend on current checkpoints of other topics")

        # Keep pinned revisions and live topic heads as separate graphs. A stale
        # edge can hide a cycle that would prevent every subsequent confirmation.
        for follow_heads in (False, True):
            pending = list(deps)
            seen = set()
            while pending:
                ancestor = self.get(pending.pop())
                if ancestor["topic"] == topic:
                    raise MemoryError("Circular topic dependency on " + topic)
                if follow_heads:
                    ancestor = self.get(self.head(ancestor["topic"]))
                if ancestor["id"] in seen:
                    continue
                seen.add(ancestor["id"])
                pending.extend(ancestor.get("depends_on", ()))

    def append(self, point, api, *, confirmation=None):
        identity, topic = point["id"], point["topic"]
        old = self.find(identity)
        if old is not None:
            if old.get("confirmation") != confirmation or point != {k: v for k, v in old.items() if k in FIELDS}:
                raise CheckpointConflict("Checkpoint ID already used with a different payload: " + identity)
            return dict(id=identity, topic=topic, status="replayed", created_at=old["created_at"])

        head = self.head(topic)
        if point["base"] != head:
            raise CheckpointConflict("Checkpoint conflict for {}. Read the current topic before updating "
                                     "(current base: {}).".format(topic, api.dumps(head)))
        if head is not None and point.get("branch_from") != self.get(head).get("branch_from"):
            raise CheckpointConflict("Cannot change branch_from for an existing topic: " + topic)
        if head is None and "branch_from" in point:
            self.get(point["branch_from"])  # Historical anchors are valid even after a new revision.
        if head is None and _page(self.conn, self.index + "current:", 1, MAX_TASK_TOPICS - 1):
            raise MemoryError("Task checkpoint topic limit reached ({} topics per project task). "
                              "Existing topics can still be updated.".format(MAX_TASK_TOPICS))
        self._check_dependencies(point)

        previous = _page(self.conn, self.stream(None), 1)
        stamp = api.next_updated_at(self.get(previous[0])["created_at"] if previous else None)
        saved = dict(point, created_at=stamp, task_updated_at=self.task_revision,
                     evidence_revisions=_evidence(self.conn, self.project, point))
        if confirmation is not None:
            if len(api.dumps(dict(point, confirmation=confirmation))) > MAX_CHARS:
                raise MemoryError("Checkpoint including confirmation exceeds 6000 characters")
            saved["confirmation"] = confirmation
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
        self.cache[identity] = saved
        self.heads[topic] = identity
        self.head_reasons.clear()
        return dict(id=identity, topic=topic, status="created", created_at=stamp)


def open_journal(conn, task_id, project):
    """Open a per-task checkpoint journal reader inside an active transaction."""
    return _Journal(conn, task_id, project)


def has_any(conn, task_id, project):
    """Return True when the task has at least one checkpoint recorded in project."""
    return bool(_Journal(conn, task_id, project).ids(True, None, 1, 0))


def put(conn, task_id, project, obj, api, settings=None):
    """Append one checkpoint under the write lock held by the command."""
    journal = _Journal(conn, task_id, project)
    existing = journal.find(obj["id"]) if isinstance(obj, dict) and isinstance(obj.get("id"), str) else None
    return journal.append(_validate(journal, obj, settings, api, existing=existing), api)


def skip_reason(value):
    """Keep the explanation short enough to include in a step or tracker receipt."""
    if (not isinstance(value, str) or not value.strip() or len(value) > 300
            or value.splitlines() != [value] or any(ord(char) < 32 for char in value)):
        raise MemoryError("Explain why no checkpoint is needed in one nonempty line of at most 300 characters")
    return value.strip()


def report_checkpoint(conn, task, project, choice, api, *, required):
    """Bind the step to a current outcome, or keep an explicit exception in its receipt."""
    if not isinstance(choice, dict) or choice.get("task") != task:
        raise MemoryError("Set checkpoint.task to the linked task returned by scenario next")
    keys = set(choice) - {"task"}
    if keys == {"skip"}:
        return dict(task=task, project=project, skip=skip_reason(choice["skip"]))
    if keys == {"id"}:
        identity = api.identifier(choice["id"], "checkpoint.id")
    elif keys == {"point"} and isinstance(choice["point"], dict):
        point = choice["point"]
        if "cleanup_experiment" in point:
            raise MemoryError("Use checkpoint put to verify cleanup_experiment, then cite checkpoint.id")
        identity = put(conn, task, project, point, api)["id"]
    else:
        raise MemoryError("Supply exactly one of checkpoint.point, checkpoint.id or checkpoint.skip")
    view = open_journal(conn, task, project).view(identity)
    if not view["current"] or view["needs_recheck"]:
        raise MemoryError("Check the current topic and evidence before citing this checkpoint")
    if required and view["status"] == "in_progress":
        raise MemoryError("Record the outcome before reporting, not just the start of the trial")
    return dict(task=task, project=project, id=identity)


def confirm(conn, task_id, project, checkpoint_id, *, new_id, by=None, reason=None, review_token=None,
            settings=None, api=None):
    """Re-confirm a current topic checkpoint against updated live entries and upstream topic heads."""
    api.identifier(checkpoint_id, "checkpoint")
    api.identifier(new_id, "id")
    if new_id == checkpoint_id:
        raise MemoryError("Supply a new checkpoint --id distinct from the confirmed checkpoint")
    if by is not None:
        api.identifier(by, "by")
    if reason is not None:
        reason = api.string(reason, "reason")
    journal = _Journal(conn, task_id, project)
    confirmation = {"by": by, "reason": reason}
    if review_token is not None:
        confirmation["review_token"] = review_token
    existing = journal.find(new_id)
    if existing is not None:
        if existing.get("base") == checkpoint_id and existing.get("confirmation") == confirmation:
            return dict(id=new_id, topic=existing["topic"], base=checkpoint_id,
                        status="replayed", created_at=existing["created_at"])
        raise CheckpointConflict("Checkpoint ID already used with a different payload: " + new_id)
    point = journal.get(checkpoint_id)
    head = journal.head(point["topic"])
    if head != checkpoint_id:
        raise CheckpointConflict("Checkpoint conflict for {}. Read the current topic before confirming "
                                 "(current base: {}).".format(point["topic"], api.dumps(head)))
    if journal.task_state == "superseded":
        raise MemoryError("Cannot confirm checkpoint on a superseded task: " + task_id)
    if "experiment" in point and _entry(conn, project, point["experiment"], "experiment")[2] == "superseded":
        raise MemoryError("Cannot confirm checkpoint with superseded experiment: " + point["experiment"])
    for src in point["sources"]:
        if src["reference"].startswith("entry:") and _entry(conn, project, src["reference"][6:])[2] == "superseded":
            raise MemoryError("Cannot confirm checkpoint with superseded source entry: " + src["reference"][6:])
    updated_deps = []
    for dep_id in point.get("depends_on", ()):
        dep_topic = journal.get(dep_id)["topic"]
        dep_head = journal.head(dep_topic)
        if not dep_head:
            raise MemoryError("Upstream dependency topic has no current checkpoint: " + dep_topic)
        dep_view = journal.view(dep_head)
        if dep_view["status"] == "invalid":
            raise MemoryError("Cannot confirm checkpoint while upstream dependency is invalid: " + dep_head)
        if dep_view["needs_recheck"]:
            raise MemoryError("Confirm upstream dependency first: " + dep_head)
        if dep_head not in updated_deps:
            updated_deps.append(dep_head)
    review = journal.confirmation_review(point)
    if review_token != (review["token"] if review else None):
        raise CheckpointConflict("Checkpoint inputs changed. Run checkpoint list again, review the exact "
                                 "dependencies and entry revisions in confirmation_review, then pass "
                                 "--review-token with its token.")
    candidate = {k: point[k] for k in FIELDS if k in point}
    candidate.update(id=new_id, base=checkpoint_id)
    if updated_deps:
        candidate["depends_on"] = updated_deps
    else:
        candidate.pop("depends_on", None)
    res = journal.append(_validate(journal, candidate, settings, api, confirming=point), api, confirmation=confirmation)
    return dict(res, base=checkpoint_id)


def search_fields(point):
    """Yield human-facing searchable strings from a checkpoint payload."""
    if not isinstance(point, dict):
        return
    for field in ("topic", "stage", "status", "summary", "why", "next_step", "revisit_when", "reopen_reason"):
        val = point.get(field)
        if isinstance(val, str) and val:
            yield val
    conds = point.get("conditions")
    if isinstance(conds, dict):
        for k, v in conds.items():
            if isinstance(k, str) and isinstance(v, str):
                yield from (k, v, k + "=" + v)
    for src in point.get("sources") or ():
        if isinstance(src, dict):
            for row in src.get("measurements") or ():
                if isinstance(row, dict):
                    for mf in ("metric", "value", "unit", "sample"):
                        if isinstance(row.get(mf), str) and row[mf]:
                            yield row[mf]
                    if isinstance(row.get("value"), str) and isinstance(row.get("unit"), str):
                        yield row["value"] + row["unit"]


def matching_tasks(conn, project, needle):
    """Match one current decision at a time, keeping both parts of the task address."""
    return {(pid, tid) for pid, tid, point in current_points(conn, project)
            if needle in " ".join(search_fields(point)).casefold()}


def readiness(conn, task_id, project):
    """Return task closure readiness across current checkpoints, or None when none exist."""
    journal = _Journal(conn, task_id, project)
    if not journal.ids(True, None, 1, 0):
        return None
    journal.preload(history=False)
    views = [journal.view(cid) for cid in journal.all_ids(history=False)]
    unfinished = [p["topic"] for p in views if p["status"] in UNFINISHED_STATUSES]
    recheck = [p["topic"] for p in views if p["needs_recheck"]]
    return {"topics": len(views), "ready_to_close": bool(views) and not unfinished and not recheck,
            "unfinished_topics": unfinished, "needs_recheck_topics": recheck}


def list_points(conn, task_id, project, *, history=False, topic=None, limit=20, offset=0, journal=None):
    journal = journal or _Journal(conn, task_id, project)
    identities = journal.ids(history, topic, limit + 1, offset)
    more = len(identities) > limit
    return dict(task=task_id, project=project, items=[journal.view(i) for i in identities[:limit]],
                has_more=more, next_offset=offset + limit if more else None)


def _brief_point(point):
    keys = ("id", "topic", "stage", "status", "summary", "why", "by", "created_at", "experiment",
            "cleanup_experiment", "next_step", "revisit_when", "reopen_reason", "needs_recheck",
            "conditions", "depends_on")
    item = {k: point[k] for k in keys if k in point}
    if "confirmation" in point:
        item["confirmation"] = {k: point["confirmation"].get(k) for k in ("by", "reason")}
    source = point["sources"][0]
    item["source"] = {k: source[k] for k in ("reference", "locator", "revision", "sha256", "measurements") if k in source}
    return item


def _with_prerequisites(journal, points, limit):
    """Keep the live basis next to the decision even when it predates the page."""
    selected = {}

    def add(point):
        selected.setdefault(point["id"], point)
        return len(selected) >= limit

    for point in points:
        if add(point):
            break
        for pinned in point.get("depends_on", ()):
            current = journal.head(journal.get(pinned)["topic"])
            if current and add(journal.view(current)):
                return list(selected.values())
    return list(selected.values())


def preview(conn, task_id, project, *, limit=3, preferred=None):
    """Keep decisions and reasons together, with an exact pointer to the full record."""
    journal = _Journal(conn, task_id, project)
    page = list_points(conn, task_id, project, limit=limit, journal=journal)
    if preferred:
        point = journal.view(preferred)
        if point["current"]:
            others = [p for p in page["items"] if p["id"] != preferred]
            page["items"] = [point, *others[:limit - 1]]
    if not page["items"]:
        return None
    items = [_brief_point(p) for p in _with_prerequisites(journal, page["items"], limit)]
    return dict(task=task_id, project=project, items=items, has_more=page["has_more"],
                read_more={"command": "checkpoint list", "task": task_id, "project": project})


def _advice(point, proposed, changes):
    if not point:
        return "no_record"
    if point["needs_recheck"]:
        return "review"
    if proposed and changes:
        return "compare_changes"
    if not proposed and point.get("conditions"):
        return "review"
    if point["status"] == "in_progress":
        return "resume"
    if point["status"] == "invalid":
        return "repeat_invalid"
    if not proposed:
        return "review"
    if point["status"] in {"done", "accepted", "rejected"}:
        return "reuse"
    return "review"


def _norm_key(value):
    return re.sub(r"[^a-z0-9\u0400-\u04ff]+", "", value.casefold())


def _rank_topics(target, topics):
    norm_target = _norm_key(target)

    def score(item):
        norm_item = _norm_key(item)
        exact_stem = norm_target and norm_item == norm_target
        sub_stem = norm_target and len(norm_target) >= 3 and (norm_target in norm_item or norm_item in norm_target)
        ratio = difflib.SequenceMatcher(None, norm_target or target.casefold(), norm_item or item.casefold()).ratio()
        return (not exact_stem, not sub_stem, -round(ratio, 4), item)

    return sorted(topics, key=score)


def _suspected_key_drift(recorded, proposed, omitted, added):
    drifts = []
    for r_key in omitted:
        nr = _norm_key(r_key)
        for p_key in added:
            np = _norm_key(p_key)
            stem_match = len(nr) >= 3 and len(np) >= 3 and (nr == np or nr in np or np in nr)
            ratio = difflib.SequenceMatcher(None, nr or r_key.casefold(), np or p_key.casefold()).ratio()
            if stem_match or ratio >= 0.65:
                drifts.append({"recorded_key": r_key, "proposed_key": p_key,
                               "recorded_value": recorded[r_key], "proposed_value": proposed[p_key]})
    return drifts


def _attempts(points):
    """Collapse confirmations newest first. Keep each genuine retry, including failures."""
    confirmed = set()
    for point in points:
        if "confirmation" in point:
            confirmed.add(point["base"])
        if point["id"] not in confirmed:
            yield point


def _past_attempts(journal, *, topic=None, conditions=None, limit=3):
    """Bound the scan separately from the result. Never present an old revision as a live constraint."""
    scan_limit = 100
    ids = journal.ids(True, topic, scan_limit + 1, 0)
    matches = []
    more = len(ids) > scan_limit
    for point in _attempts(map(journal.get, ids[:scan_limit])):
        identity = point["id"]
        if journal.head(point["topic"]) == identity:
            continue
        if conditions is not None and point.get("conditions") != conditions:
            continue
        if point["status"] not in {"rejected", "invalid", "inconclusive"}:
            continue
        if len(matches) == limit:
            more = True
            break
        matches.append(dict(_brief_point(journal.view(identity)), current=False))
    return matches, more


def list_arguments(task_id, project):
    return shlex.join(_task_command("list", task_id, *_option("--project", project))[1:])


def handoff(conn, task_id, project):
    """Build read-only decision context for one explicitly linked production task."""
    journal = _Journal(conn, task_id, project)
    ids = journal.all_ids(history=False)
    if not ids:
        return None
    journal.preload()
    points = [journal.view(cid) for cid in ids]
    # Stable sort keeps reverse chronology within each priority.
    points.sort(key=lambda p: (p["status"] != "in_progress", not p["needs_recheck"], p["status"] != "rejected"))
    selected = _with_prerequisites(journal, points, 6)
    past, more = _past_attempts(journal, limit=2)
    result = dict(task=task_id, project=project, task_state=journal.task_state,
                  items=[], past_attempts=[], past_attempts_truncated=more)
    remaining = 7600
    for key, rows in (("items", map(_brief_point, selected)), ("past_attempts", past)):
        for row in rows:
            size = len(json.dumps(row, ensure_ascii=False))
            if size > remaining:
                if key == "past_attempts":
                    result["past_attempts_truncated"] = True
                break
            result[key].append(row)
            remaining -= size
    result["omitted_topics"] = len(ids) - len(result["items"])
    return result


def check(conn, task_id, project, topic, proposed):
    """Compare recorded inputs. Advice never grants permission to repeat an action."""
    _conditions(proposed)
    journal = _Journal(conn, task_id, project)
    head_id = journal.head(topic)
    point = journal.view(head_id) if head_id else None
    recorded = point.get("conditions", {}) if point else {}
    changes = {key: dict(previous=recorded.get(key), proposed=proposed.get(key))
               for key in sorted(set(recorded) | set(proposed)) if recorded.get(key) != proposed.get(key)}
    result = dict(task=task_id, project=project, topic=topic, checkpoint=point, changes=changes,
                  action=_advice(point, proposed, changes))
    if point and proposed and point["base"] is not None:
        matches, more = _past_attempts(journal, topic=topic, conditions=proposed)
        result.update(past_attempts=matches, past_attempts_truncated=more)
        if matches or more:
            result["history_command"] = shlex.join(_task_command(
                "list", task_id, *_option("--project", project), *_option("--topic", topic), "--history"))
    if point is None:
        topics = journal.topics()
        if topics:
            ranked = _rank_topics(topic, topics)
            result["existing_topics"] = ranked[:20]
            if len(ranked) > 20:
                result["existing_topics_truncated"] = True
    elif changes:
        omitted = sorted(k for k in recorded if k not in proposed)
        added = sorted(k for k in proposed if k not in recorded)
        if omitted:
            result["omitted_conditions"] = omitted
        if omitted and added:
            drift = _suspected_key_drift(recorded, proposed, omitted, added)
            if drift:
                result["suspected_key_drift"] = drift
    return result


def _detect_language(texts):
    cyrillic = latin = 0
    for text in texts:
        for ch in text or "":
            if "\u0400" <= ch <= "\u04ff":
                cyrillic += 1
            elif ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
                latin += 1
    return "ru" if cyrillic and cyrillic * 3 >= latin else "en"


def _task_meta(conn, task_id, project):
    from . import decision_cards
    row = conn.execute(
        "SELECT e.id, e.title, e.summary, e.work_state, e.knowledge_state, e.verified_at, e.updated_at "
        "FROM entry_projects p JOIN entries e ON e.id=p.entry_id WHERE p.project_id=? AND p.entry_id=?",
        (project, task_id),
    ).fetchone()
    if not row:
        raise MemoryError("Expected task in project {}: {}".format(project, task_id))
    meta = dict(zip(("id", "title", "summary", "work_state", "knowledge_state", "verified_at", "updated_at"), row))
    raw_card = _value(conn, decision_cards.KEY_PREFIX + task_id)
    saved_card = json.loads(raw_card) if raw_card else None
    meta["decision_card"] = (saved_card.get("card")
                             if isinstance(saved_card, dict) and saved_card.get("updated_at") == meta["updated_at"]
                             else None)
    schema = conn.execute("PRAGMA user_version").fetchone()[0]
    if schema >= 5:
        board = conn.execute(
            "SELECT stage, owner, result FROM tracker_board WHERE task_id=?", (task_id,)
        ).fetchone()
        if board:
            meta["board"] = dict(zip(("stage", "owner", "result"), board))
    return meta


class _ArtifactChecks:
    """Snapshot a bounded manifest in SQLite, then verify the bytes after the transaction."""

    def __init__(self, conn, schema):
        from . import artifact_objects, artifact_workspace

        self.store = artifact_workspace.metadata(conn, "artifact_store_uuid") if schema >= 6 else None
        self.remaining = artifact_objects.MAX_FILES
        self.manifests = {}

    def prepare(self, conn, project, uri):
        from . import artifact_objects, artifact_shortlinks
        from .errors import ArtifactError

        if not self.store:
            return dict(in_project=False, status="unavailable")
        try:
            uri = artifact_shortlinks.expand(conn, uri, project=project)
            entity, uid, path = artifact_objects.parse(uri, self.store)
        except ArtifactError:
            return dict(in_project=False, status="unavailable")
        info = dict(canonical_uri=uri, in_project=False)
        row = conn.execute(
            """SELECT EXISTS (SELECT 1 FROM artifact_projects p WHERE p.entity_id=v.entity_id AND p.project_id=?)
               FROM artifact_versions v WHERE v.entity_id=? AND v.version_uid=? AND v.closed=1""",
            (project, entity, uid),
        ).fetchone()
        if not row or not row[0]:
            return dict(info, status="outside_project" if row else "unavailable")
        info["in_project"] = True
        short = artifact_shortlinks.existing(conn, uri)
        if short:
            info["short_uri"] = short
        if uri not in self.manifests:
            rows = conn.execute(
                """SELECT f.sha256,b.size_bytes FROM artifact_files f LEFT JOIN artifact_blobs b USING(sha256)
                   WHERE f.entity_id=? AND f.version_uid=? AND (? IS NULL OR f.path=?) LIMIT ?""",
                (entity, uid, path, path, self.remaining + 1),
            ).fetchall()
            if len(rows) > self.remaining:
                self.manifests[uri] = None
            else:
                self.remaining -= len(rows)
                self.manifests[uri] = [tuple(row) for row in rows]
        files = self.manifests[uri]
        if files is None:
            return dict(info, status="unchecked")
        if not files:
            return dict(info, status="unavailable")
        return dict(info, status="unchecked", _manifest=uri, _file_sha=files[0][0] if path else None)

    def verify(self, settings, deadline):
        from . import artifact_objects as objects, artifact_workspace
        from .errors import ArtifactError

        if not self.manifests or settings is None:
            return {}
        try:
            record = artifact_workspace.registration(settings)
            artifact_workspace.check_uuid(self.store, record)
            root = artifact_workspace.store_root(record)
        except (ArtifactError, OSError):
            return dict.fromkeys(self.manifests, "unavailable")
        budget = objects.MAX_TOTAL
        cache = {}
        results = {}
        for uri, files in self.manifests.items():
            status = "unchecked" if files is None else "verified"
            for sha, size in files or ():
                if (sha, size) not in cache:
                    if not isinstance(size, int) or not 0 <= size <= objects.MAX_FILE:
                        status = "unavailable"
                        break
                    if size > budget or time.monotonic() >= deadline:
                        status = "unchecked"
                        break
                    budget -= size
                    try:
                        objects.verified(objects.blob_path(root, sha), sha, size)
                        cache[sha, size] = "verified"
                    except (ArtifactError, OSError):
                        cache[sha, size] = "unavailable"
                status = cache[sha, size]
                if status != "verified":
                    break
            results[uri] = status
        return results


def _verify_source_db(conn, project, point, source, schema, checks):
    from . import artifacts

    ref = source["reference"]
    info = {k: source[k] for k in ("reference", "label", "locator", "revision", "sha256", "type") if k in source}
    if artifacts.artifact_source(source):
        info.update(source_kind="artifact", **checks.prepare(conn, project, ref))
        stored = info.pop("_file_sha", None)
        if "_manifest" in info and source.get("sha256") and source["sha256"] != stored:
            info.pop("_manifest")
            info["status"] = "digest_mismatch"
        return info
    if ref.startswith("entry:"):
        entry_id = ref[6:]
        expected = point.get("evidence_revisions", {}).get(entry_id)
        try:
            _, revision, state = _entry(conn, project, entry_id)
        except MemoryError:
            info.update(source_kind="entry", entry_id=entry_id, in_project=False, status="unavailable")
            return info
        if state == "superseded":
            status = "superseded"
        elif expected and revision != expected:
            status = "changed"
        else:
            status = "verified"
        info.update(source_kind="entry", entry_id=entry_id, in_project=True,
                    current_revision=revision, recorded_revision=expected, status=status)
        return info
    if ref.startswith("entity:") and schema >= 2:
        entity_id = ref[7:]
        row = conn.execute("SELECT kind, knowledge_state FROM entities WHERE id=?", (entity_id,)).fetchone()
        if row is None:
            info.update(source_kind="entity", entity_id=entity_id, in_project=False, status="unavailable")
            return info
        ent_kind, ent_state = row
        routable = ent_kind in {"artifact", "concept", "tool"} and project in entity_projects(
            conn, ref, ent_kind, ["confirmed"]
        )
        status = "superseded" if ent_state == "superseded" else "verified"
        if not routable:
            status = "outside_project"
        info.update(source_kind="entity", entity_id=entity_id, in_project=routable, status=status)
        return info
    if source.get("git", {}).get("mode") == "worktree":
        info.update(source_kind="worktree_snapshot", _worktree_source=source)
        return info
    info.update(source_kind="external", status="external")
    return info


def _experiment_state(conn, project, point):
    if "experiment" not in point:
        return None
    exp_id = point["experiment"]
    expected = point.get("evidence_revisions", {}).get(exp_id)
    try:
        _, revision, state = _entry(conn, project, exp_id, "experiment")
    except MemoryError:
        return {"id": exp_id, "status": "unavailable", "recorded_revision": expected}
    if state == "superseded":
        status = "superseded"
    elif expected and revision != expected:
        status = "changed"
    else:
        status = "unchanged"
    return {"id": exp_id, "status": status, "recorded_revision": expected,
            "current_revision": revision, "knowledge_state": state}


def _recovery_action(point, scratch):
    if point["needs_recheck"]:
        return "recheck_evidence"
    status = point["status"]
    if status == "in_progress":
        if scratch is not None:
            if scratch["status"] == "intact":
                return "resume_scratch"
            if scratch["status"] in {"cleaned", "partial", "unavailable"}:
                return "recreate_environment"
        return "resume_step"
    if status == "invalid":
        return "fix_and_rerun"
    if status == "inconclusive":
        return "collect_missing_evidence"
    if status == "proposed":
        return "await_decision"
    return "revisit_conditions"


def _option(name, value):
    return [name + "=" + value] if value.startswith("-") else [name, value]


def _task_command(command, task_id, *options):
    args = [*options, "--", task_id] if task_id.startswith("-") else [task_id, *options]
    return ["richi", "checkpoint", command, *args]


def _build_continuation(task_meta, project, items, settled, lang, *, past=(), past_truncated=False, store=()):
    task_id = task_meta["id"]
    scope = _option("--project", project)
    commands = []
    seen_cmds = set()

    def add_cmd(argv):
        cmd = shlex.join([argv[0], *store, *argv[1:]])
        if cmd not in seen_cmds:
            seen_cmds.add(cmd)
            commands.append(cmd)

    add_cmd(["richi", "entry", "get", *(["--"] if task_id.startswith("-") else []), task_id])
    add_cmd(_task_command("list", task_id, *scope))
    for item in items:
        point = item["checkpoint"]
        selection = [*scope, *_option("--topic", point["topic"])]
        add_cmd(_task_command("resume", task_id, *selection))
        add_cmd(_task_command("list", task_id, *selection, "--history"))
        if point.get("conditions"):
            args = [s for k, v in sorted(point["conditions"].items()) for s in _option("--condition", k + "=" + v)]
            add_cmd(_task_command("check", task_id, *selection, *args))
        if "cleanup_experiment" in point:
            add_cmd(["richi", "cleanup", "report", point["cleanup_experiment"]])
        for src in item["verified_sources"]:
            if src["source_kind"] == "artifact" and src["status"] == "verified":
                target = src.get("short_uri") or src["canonical_uri"]
                is_file = src["canonical_uri"].rsplit("/versions/", 1)[-1].count("/") >= 1 or bool(src.get("sha256"))
                if is_file:
                    add_cmd(["richi", "artifact", "cat", target])
                else:
                    add_cmd(["richi", "artifact", "show", target, *scope])

    ru = lang == "ru"
    lines = [
        ("Продолжи исследование по задаче {} в проекте {} ({})." if ru else
         "Continue the investigation for task {} in project {} ({}).").format(task_id, project, task_meta["title"]),
        ("Сохранённые контрольные точки — свидетельства прошлых проверок, а не разрешение выполнять старые команды без сверки."
         if ru else
         "Recorded checkpoints are historical evidence, not authority to re-run prior commands without checking current code and conditions."),
    ]
    if items:
        lines.extend(["", "Темы для продолжения:" if ru else "Topics to continue:"])
        item_fmt = ("- Тема «{}» (точка {}, статус {}, действие {}): {}" if ru else
                    "- Topic '{}' (checkpoint {}, status {}, recovery {}): {}")
        for item in items:
            p = item["checkpoint"]
            lines.append(item_fmt.format(p["topic"], p["id"], p["status"], item["recovery_action"], p["summary"]))
            lines.append(("  Основание: {}" if ru else "  Reason: {}").format(p["why"]))
            if p.get("conditions"):
                cond_txt = ", ".join("{}={}".format(k, v) for k, v in sorted(p["conditions"].items()))
                lines.append(("  Условия: {}" if ru else "  Conditions: {}").format(cond_txt))
            if p.get("recheck_reasons"):
                lines.append(("  Требует перепроверки: {}" if ru else "  Recheck reasons: {}").format(
                    ", ".join(p["recheck_reasons"])))
            if item.get("scratch") and item["scratch"]["status"] != "unchecked":
                lines.append(("  Временные файлы эксперимента ({}): {}" if ru else
                              "  Experiment scratch state ({}): {}").format(
                    p["cleanup_experiment"], item["scratch"]["status"]))
            if p.get("next_step"):
                lines.append(("  Следующий вопрос / шаг: {}" if ru else "  Next question / step: {}").format(p["next_step"]))
            if p.get("revisit_when"):
                lines.append(("  Условие пересмотра: {}" if ru else "  Reconsider when: {}").format(p["revisit_when"]))
    if past or past_truncated:
        lines.extend(["", ("Ранее по этим темам. Сверь условия с текущей версией." if ru else
                           "Earlier attempts. Compare these inputs with the current revision.")])
        for old in past:
            conditions = ", ".join(f"{k}={v}" for k, v in sorted(old.get("conditions", {}).items()))
            lines.append("- {} ({}, {}, {}) — {} — {} · {}".format(
                old["topic"], old["id"], old["status"], conditions or "—", old["summary"],
                old["why"], old["source"]["reference"]))
        if past_truncated:
            lines.append("Часть истории скрыта. Проверь историю тем." if ru else
                         "Some history is omitted. Read the topic histories.")
    if settled:
        lines.extend(["", ("Действующие решения по другим темам (учитывай как контекст и ограничения):" if ru else
                           "Established decisions on other topics:")])
        settled_fmt = "- «{}» ({}, {}): {}" if ru else "- '{}' ({}, {}): {}"
        direct = {cid for item in items for cid in item["checkpoint"].get("depends_on", ())}
        ordered = sorted(settled, key=lambda p: (p["id"] not in direct, p["status"] != "rejected"))
        for p in ordered[:8]:
            lines.append(settled_fmt.format(p["topic"], p["status"], p["id"], p["summary"]))
            lines.append(("  Основание: {}" if ru else "  Reason: {}").format(p["why"]))
            if p.get("conditions"):
                cond = ", ".join(f"{k}={v}" for k, v in sorted(p["conditions"].items()))
                lines.append(("  Условия: {}" if ru else "  Conditions: {}").format(cond))
            if p.get("revisit_when"):
                lines.append(("  Пересмотреть при: {}" if ru else "  Reconsider when: {}").format(p["revisit_when"]))
            source = p["sources"][0]
            lines.append(("  Источник: " if ru else "  Source: ") + source["reference"] +
                         (" · " + source["locator"] if source.get("locator") else ""))
        if len(ordered) > 8:
            lines.append(("Ещё решений вне выдержки: {}. Проверь полный результат checkpoint resume."
                          if ru else "{} decisions omitted. Read the full checkpoint resume result.").format(len(ordered) - 8))
            add_cmd(_task_command("resume", task_id, *_option("--project", project)))
    lines.append("Если запись разрешена, сохрани решение, отказ, изменение условий или паузу с причиной и источником "
                 "через checkpoint put до передачи задачи. Пропускай рутинные шаги." if ru else
                 "When writes are authorized, use checkpoint put before handoff for a decision, failure, "
                 "changed conditions or a pause. Include the reason and source. Skip routine steps.")
    lines.extend(["", ("Сначала проверь состояние и источники через CLI, затем предложи следующий проверяемый шаг."
                       if ru else
                       "Inspect the task and cited sources via the CLI commands first, then propose the next verifiable step.")])
    return {"language": lang, "commands": commands, "prompt": "\n".join(lines)}


def resumable_count(conn, task_id, project, *, journal=None):
    journal = journal or _Journal(conn, task_id, project)
    journal.preload(history=False)
    total = 0
    for identity in journal.all_ids(history=False):
        point = journal.view(identity)
        if point["needs_recheck"] or point["status"] in UNFINISHED_STATUSES:
            total += 1
    return total


def prepare_resume(conn, task_id, project, *, topic=None, journal=None):
    """Collect SQLite state for resume inside the caller's read transaction."""
    journal = journal or _Journal(conn, task_id, project)
    journal.preload(history=False)
    task_meta = _task_meta(conn, task_id, project)
    schema = conn.execute("PRAGMA user_version").fetchone()[0]
    all_heads = [journal.view(i) for i in journal.all_ids(history=False)]
    checks = _ArtifactChecks(conn, schema)
    # Check every settled constraint too. A missing upstream file invalidates its consumers.
    prepared = [{
        "point": point,
        "exp_state": _experiment_state(conn, project, point),
        "db_sources": [_verify_source_db(conn, project, point, src, schema, checks) for src in point["sources"]],
    } for point in all_heads]
    past, truncated = _past_attempts(journal, topic=topic)
    return {"task_id": task_id, "project": project, "topic": topic, "task_meta": task_meta,
            "all_heads": all_heads, "artifact_checks": checks, "prepared": prepared,
            "past_attempts": past, "past_attempts_truncated": truncated}


def _verify_resume_sources(state, settings):
    from . import git_evidence

    deadline = time.monotonic() + 5.0
    artifacts = state["artifact_checks"].verify(settings, deadline)
    snapshots = {}
    snap_dir = git_evidence.snapshot_directory(settings.database) if settings is not None else None
    consumers = {}
    invalid = {}
    rows = {}
    for row in state["prepared"]:
        point = row["point"]
        cid = point["id"]
        for dep in point.get("depends_on", ()):
            consumers.setdefault(dep, []).append(cid)
        verified = []
        for src in row["db_sources"]:
            info = dict(src)
            manifest = info.pop("_manifest", None)
            if manifest is not None:
                info["status"] = artifacts.get(manifest, "unchecked")
            wt_source = info.pop("_worktree_source", None)
            if wt_source is not None:
                key = (wt_source["git"]["snapshot"], wt_source["sha256"])
                if key not in snapshots and snap_dir is not None and time.monotonic() < deadline:
                    try:
                        git_evidence._snapshot(wt_source, snap_dir)
                        snapshots[key] = "verified"
                    except (git_evidence.GitEvidenceError, OSError):
                        snapshots[key] = "unavailable"
                info["status"] = snapshots.get(key, "unchecked")
            verified.append(info)
        statuses = {s["status"] for s in verified}
        if statuses - {"verified", "external"}:
            invalid[cid] = cid
        available = False if cid in invalid else (None if "external" in statuses else True)
        rows[cid] = dict(row, verified_sources=verified, all_sources_available=available)

    pending = deque(invalid)
    while pending:
        cid = pending.popleft()
        for child in consumers.get(cid, ()):
            if child not in invalid:
                invalid[child] = invalid[cid]
                pending.append(child)
    for cid, source in invalid.items():
        p = rows[cid]["point"]
        reason = "source_unverified" if source == cid else "dependency_evidence:" + source
        rows[cid]["point"] = dict(p, needs_recheck=True, recheck_reasons=[*p["recheck_reasons"], reason])
    return rows.values()


def finish_resume(state, settings=None, *, store=()):
    """Complete filesystem checks outside SQLite locks before recommending a recovery step."""
    from . import cleanup

    project = state["project"]
    topic = state["topic"]
    selected, settled = [], []
    for row in _verify_resume_sources(state, settings):
        point = row["point"]
        needs_attention = point["needs_recheck"] or point["status"] in UNFINISHED_STATUSES
        if topic == point["topic"] or (topic is None and needs_attention):
            selected.append(row)
        elif not needs_attention and point["status"] in _SETTLED_STATUSES:
            settled.append(dict(point, all_sources_available=row["all_sources_available"],
                                verified_sources=row["verified_sources"]))

    has_cleanup = any("cleanup_experiment" in row["point"] for row in selected)
    claims = cleanup.live_claims(settings) if has_cleanup else None
    cleanup_cache = {}
    deadline = time.monotonic() + 5.0
    items = []
    for row in selected:
        point = row["point"]
        scratch = (cleanup.recovery_state(settings, point["cleanup_experiment"], checked_project=project,
                                          claims=claims, cache=cleanup_cache, deadline=deadline)
                   if "cleanup_experiment" in point else None)
        entry = {"topic": point["topic"], "checkpoint": point, "recovery_action": _recovery_action(point, scratch),
                 "verified_sources": row["verified_sources"], "all_sources_available": row["all_sources_available"]}
        if row["exp_state"] is not None:
            entry["experiment_entry"] = row["exp_state"]
        if scratch is not None:
            entry["scratch"] = scratch
        items.append(entry)

    task_meta = state["task_meta"]
    all_heads = state["all_heads"]
    texts = [task_meta["title"], *(p["summary"] for p in all_heads), *(p["why"] for p in all_heads)]
    lang = _detect_language(texts)
    settled_brief = [{k: p[k] for k in ("id", "topic", "stage", "status", "summary", "why", "by",
                                        "conditions", "created_at", "revisit_when", "depends_on",
                                        "verified_sources", "all_sources_available") if k in p}
                     for p in settled]
    return {
        "task": {"id": task_meta["id"], "title": task_meta["title"], "work_state": task_meta["work_state"],
                 "knowledge_state": task_meta["knowledge_state"], "board": task_meta.get("board")},
        "project": project, "topic": state["topic"],
        "resumable_count": len(items), "settled_count": len(settled),
        "items": items, "settled": settled_brief,
        "past_attempts": state["past_attempts"], "past_attempts_truncated": state["past_attempts_truncated"],
        "continuation": _build_continuation(task_meta, project, items, settled, lang, store=store,
                                            past=state["past_attempts"], past_truncated=state["past_attempts_truncated"]),
    }


def resume(conn, task_id, project, *, topic=None, settings=None):
    """Inspect interrupted or invalidated task topics, surviving scratch state and verified sources."""
    return finish_resume(prepare_resume(conn, task_id, project, topic=topic), settings)


def diff_points(conn, task_id, project, before_id, after_id, *, journal=None):
    """Compare two checkpoints in the same task and project without modifying state."""
    return analysis.diff_points(journal or _Journal(conn, task_id, project), before_id, after_id)


def impact(conn, task_id, project, checkpoint_id, *, journal=None):
    """Trace dependent conclusions and related records in the same project."""
    journal = journal or _Journal(conn, task_id, project)
    return analysis.impact(journal, checkpoint_id, _task_meta(conn, task_id, project))


def _ru_plural(count, one, few, many):
    rem100 = abs(count) % 100
    if 11 <= rem100 <= 19:
        return many
    return one if rem100 % 10 == 1 else few if 2 <= rem100 % 10 <= 4 else many


def _md_inline(value):
    return re.sub(r"[\r\n]+", " ", str(value if value is not None else "")).strip()


def _md_bullet(value, indent="  "):
    parts = re.split(r"\r\n|\r|\n", str(value if value is not None else ""))
    if len(parts) <= 1:
        return parts[0]
    return ("\n" + indent).join(part for part in parts)


def _md_code(value):
    text = re.sub(r"[\r\n]+", " ", str(value if value is not None else ""))
    runs = [len(m.group(0)) for m in re.finditer(r"`+", text)]
    fence = "`" * ((max(runs) + 1) if runs else 1)
    if not text or text.startswith(("`", " ")) or text.endswith(("`", " ")):
        return fence + " " + text + " " + fence
    return fence + text + fence


def _md_cell(value):
    text = str(value if value is not None else "—")
    text = text.replace("\\", "\\\\").replace("|", "\\|")
    text = re.sub(r"[\r\n]+", " ", text).strip()
    return text or "—"


def _report_source(source):
    return {k: source[k] for k in ("reference", "short_uri", "label", "locator", "revision", "sha256", "type", "observed_at")
            if k in source}


def _md_citations(point):
    citations = []
    for src in point["sources"]:
        parts = [src.get("short_uri") or src["reference"]]
        parts.extend(src[key] for key in ("locator", "revision") if src.get(key))
        if src.get("sha256"):
            parts.append("sha256:" + src["sha256"][:16])
        citations.append(" · ".join(_md_code(part) for part in parts))
    return ", ".join(citations)


def _render_report_markdown(data, lang, *, web=False):
    # Publication, clipboard and CLI use the same source. Only the web preview
    # separates authored blocks from labels and quotes literal metadata.
    # All fields have LF line endings by this point. Use a private CR marker
    # while composing the preview so only the reader has to parse fences.
    def bounded(body):
        return body + "\r" if "```" in body or "~~~" in body else body

    def join_preview(parts, key, widths_key):
        text = "\n".join(parts)
        if "\r" in text:
            data[key] = [i + 1 for i, line in enumerate(text.split("\n")) if line.endswith("\r")]
            text = text.replace("\r", "")
        if "\0" in text:
            # Richi strings cannot contain NUL. Keep the Markdown clean and send
            # the widths between boundaries in JavaScript string units.
            chunks = text.split("\0")
            data[widths_key] = [len(chunk.encode("utf-16-le")) // 2 for chunk in chunks[:-1]]
            text = "".join(chunks)
        return text

    def literal(value):
        text = _md_inline(value)
        if web and re.search(r"[\\`*_~\[\]#]|  ", text):
            return _md_code(text)
        return text

    def field(value, *, inline=False, indent="  "):
        if not web:
            return _md_inline(value) if inline else _md_bullet(value)
        body = _md_bullet(value, indent)
        # In a recap, an unmatched backtick must never borrow a generated
        # delimiter from a citation or a neighbouring field.
        if ((inline and "`" in body) or "\n" in body
                or re.match(r"^(?: {4}|\t| {0,3}(?:[#>|]|[-*+]\s|\d+[.)]\s|~~~|```))", body)):
            return "\n\n" + indent + bounded(body) + ("\n\n" + indent if inline else "")
        return "\0" + body + "\0" if inline else body

    ru = lang == "ru"
    task = data["task"]
    counts = data["counts"]
    lines = [
        "# {}: {}".format("Итоговый отчёт по решениям задачи" if ru else "Task decision report",
                          literal(task["title"] or task["id"])),
        "",
    ]
    if ru:
        lead = "Задача {} в проекте {} содержит {} {} ({} {}).".format(
            _md_code(task["id"]), _md_code(data["project"]),
            counts["topics"], _ru_plural(counts["topics"], "тему", "темы", "тем"),
            counts["revisions"], _ru_plural(counts["revisions"], "запись в журнале", "записи в журнале", "записей в журнале"))
        verdict = ("В журнале нет открытых тем и изменений в связанных записях. Проверьте доступность файлов через `checkpoint resume`."
                   if data["ready_to_close"] else
                   ("Отчёт содержит открытые или требующие перепроверки выводы "
                    "(требуют перепроверки: {}, не завершены: {}). Проверьте их перед закрытием задачи.").format(
                        counts["needs_recheck"], counts["unfinished_topics"]))
    else:
        lead = "Task {} in project {} records {} {} across {} {}.".format(
            _md_code(task["id"]), _md_code(data["project"]),
            counts["topics"], "topic" if counts["topics"] == 1 else "topics",
            counts["revisions"], "checkpoint" if counts["revisions"] == 1 else "checkpoints")
        verdict = ("The journal has no open topics or changed entry pins. Check file availability with `checkpoint resume`."
                   if data["ready_to_close"] else
                   ("Some topics remain unfinished or require rechecking "
                    "(needs_recheck: {}, unfinished: {}). Resolve them before treating this report as final.").format(
                        counts["needs_recheck"], counts["unfinished_topics"]))
    lines.extend([lead + " " + verdict, ""])

    if task.get("decision_card"):
        card = task["decision_card"]
        dec = card["decision"]
        lines.append("## {}".format("Ключевое решение карточки задачи" if ru else "Task decision card"))
        lines.append("")
        lines.append("- **{}:** {}".format("Вопрос" if ru else "Question", field(card["question"])))
        status_txt = _md_inline(dec["status"])
        if dec.get("text"):
            lines.append("- **{} ({}, {}):** {}".format(
                "Решение" if ru else "Decision", status_txt, literal(dec.get("by", "—")), field(dec["text"])))
        else:
            lines.append("- **{}:** {}".format("Статус" if ru else "Status", status_txt))
        if card.get("reconsider_when"):
            lines.append("- **{}:** {}".format("Когда пересмотреть" if ru else "Reconsider when",
                                               field(card["reconsider_when"])))
        lines.append("")

    if data["flagged_decisions"]:
        lines.append("## {}".format("Требуют перепроверки" if ru else "Conclusions requiring recheck"))
        lines.append("")
        for p in data["flagged_decisions"]:
            reasons = ", ".join(literal(r) for r in p["recheck_reasons"])
            lines.append("- **{}** ({}, {}): {} — *{}: {}*".format(
                literal(p["topic"]), _md_code(p["id"]), _md_code(p["status"]),
                field(p["summary"], inline=True), "причины" if ru else "reasons", reasons))
        lines.append("")

    lines.append("## {}".format("Действующие выводы по темам" if ru else "Current decisions by topic"))
    lines.append("")
    if not data["active_decisions"]:
        lines.append("_{}_".format("Среди актуальных выводов нет принятых или завершённых." if ru
                                   else "No current conclusions marked accepted or done."))
        lines.append("")
    for p in data["active_decisions"]:
        lines.append("### {} ({}, {})".format(literal(p["topic"]), _md_code(p["status"]), _md_code(p["id"])))
        lines.append("")
        summary = re.sub(r"\r\n|\r", "\n", p["summary"])
        lines.append(bounded(summary) if web else summary.strip())
        lines.append("")
        lines.append("- **{}:** {}".format("Основание" if ru else "Why", field(p["why"])))
        lines.append("- **{}:** {} · {}".format("Автор и этап" if ru else "Author & stage",
                                                literal(p["by"]), literal(p["stage"])))
        if p.get("conditions"):
            cond = ", ".join(_md_code("{}={}".format(k, v)) for k, v in sorted(p["conditions"].items()))
            lines.append("- **{}:** {}".format("Условия применимости" if ru else "Conditions", cond))
        if p.get("revisit_when"):
            lines.append("- **{}:** {}".format("Когда пересмотреть" if ru else "Reconsider when",
                                               field(p["revisit_when"])))
        lines.append("- **{}:** {}".format("Источники" if ru else "Sources", _md_citations(p)))
        lines.append("")

    if data["rejected_and_failed"]:
        lines.append("## {}".format("Отклонённые варианты и неудачные попытки" if ru
                                    else "Rejected alternatives and failed attempts"))
        lines.append("")
        for item in data["rejected_and_failed"]:
            p = item["checkpoint"]
            cond = (", ".join(_md_code("{}={}".format(k, v)) for k, v in sorted(p["conditions"].items()))
                    if p.get("conditions") else ("не указаны" if ru else "none recorded"))
            lines.append("- **{}** ({}, {}, {}): {} — {} ({}: {}).".format(
                literal(p["topic"]), _md_code(p["id"]), _md_code(p["status"]), literal(p["by"]),
                field(p["summary"], inline=True), field(p["why"], inline=True),
                "условия" if ru else "conditions", cond))
            stage = _md_inline(p["stage"])
            lines.append("  - {} · {}".format(_md_code(stage) if web else stage, _md_citations(p)))
            if item.get("resolved_by"):
                res = item["resolved_by"]
                lines.append("  - *{}:* {} ({}) — {}".format(
                    "Дальнейший ход темы" if ru else "Later outcome on topic",
                    _md_code(res["id"]), _md_code(res["status"]),
                    field(res.get("reopen_reason") or res["summary"], inline=True, indent="    ")))
        if data.get("rejected_and_failed_omitted"):
            omitted_n = data["rejected_and_failed_omitted"]
            lines.extend(["", "_{}_".format(
                "Скрыто более ранних исторических попыток: {} (доступны через richi checkpoint list --history).".format(omitted_n)
                if ru else "{} earlier historical failed attempts omitted (read via richi checkpoint list --history).".format(omitted_n))])
        lines.append("")

    if data["measurements"]:
        lines.append("## {}".format("Сводная таблица измерений" if ru else "Consolidated measurements"))
        lines.append("")
        columns = (["Метрика", "Значение", "Выборка", "Тема и точка", "Источник"] if ru
                   else ["Metric", "Value", "Sample", "Topic & checkpoint", "Source"])
        if web:
            data["before_measurements"] = join_preview(lines, "before_measurement_breaks", "before_measurement_widths")
            data["measurement_columns"] = columns
            lines = []
        else:
            lines.append("| " + " | ".join(columns) + " |")
            lines.append("|---|---|---|---|---|")
        for row in data["measurements"]:
            src = row.get("short_uri") or row["reference"]
            if row.get("locator"):
                src = "{} ({})".format(src, row["locator"])
            for key in ("revision", "label", "observed_at", "sha256"):
                if row.get(key):
                    src += " · " + row[key]
            state_note = "" if row["current"] else (" [история]" if ru else " [historical]")
            if web:
                row["display_source"] = src
                continue
            lines.append("| {} | {} | {} | {} ({}){} | {} |".format(
                _md_cell(row["metric"]), _md_cell(row["value"] + " " + row["unit"]), _md_cell(row["sample"]),
                _md_cell(row["topic"]), _md_code(row["checkpoint_id"]).replace("|", "\\|"), state_note, _md_cell(src)))
        if data.get("measurements_omitted"):
            omitted_m = data["measurements_omitted"]
            lines.extend(["", "_{}_".format("Скрыто более ранних исторических измерений: {}.".format(omitted_m) if ru
                                            else "{} earlier historical measurements omitted.".format(omitted_m))])
        lines.append("")

    if data["open_items"]:
        lines.append("## {}".format("Открытые шаги и условия пересмотра" if ru
                                    else "Open steps and reconsideration triggers"))
        lines.append("")
        for item in data["open_items"]:
            parts = ["**{}** ({}, {})".format(literal(item["topic"]), _md_code(item["id"]), _md_code(item["status"]))]
            if item["status"] in {"in_progress", "proposed"} or item["needs_recheck"]:
                parts.extend((field(item["summary"], inline=True), field(item["why"], inline=True),
                              literal(item["by"]) + " · " + literal(item["stage"])))
                if item.get("conditions"):
                    parts.append(", ".join(_md_code(k + "=" + v) for k, v in sorted(item["conditions"].items())))
                parts.append(_md_citations(item))
            if item.get("next_step"):
                parts.append("{}: {}".format("следующий шаг" if ru else "next step", field(item["next_step"], inline=True)))
            if item.get("revisit_when"):
                parts.append("{}: {}".format("пересмотреть при" if ru else "reconsider when", field(item["revisit_when"], inline=True)))
            if item.get("needs_recheck"):
                parts.append("{}: {}".format("перепроверить" if ru else "recheck",
                                             ", ".join(literal(r) for r in item["recheck_reasons"])))
            lines.append("- " + " — ".join(parts))
        lines.append("")

    if data["sources"]:
        lines.append("## {}".format("Источники" if ru else "Sources"))
        lines.append("")
        for idx, src in enumerate(data["sources"], 1):
            label = src.get("short_uri") or src["reference"]
            extra = [literal(src[k]) for k in ("reference", "label", "locator", "revision")
                     if src.get(k) and (k != "reference" or src.get("short_uri"))]
            if src.get("sha256"):
                extra.append("sha256:" + src["sha256"][:16])
            lines.append("{}. {}{}".format(idx, _md_code(label), " — " + " · ".join(extra) if extra else ""))
        if data.get("sources_omitted"):
            omitted_s = data["sources_omitted"]
            lines.extend(["", "_{}_".format("Скрыто более ранних исторических источников: {}.".format(omitted_s) if ru
                                            else "{} earlier historical sources omitted.".format(omitted_s))])
        lines.append("")

    if data.get("history_command"):
        lines.append("## " + ("Полная история" if ru else "Full history"))
        lines.append("")
        lines.append(("Откройте все записи. Для следующих страниц используйте --offset со значением next_offset."
                      if ru else "Read all revisions. For each further page, pass next_offset as --offset."))
        lines.extend(["", _md_code(data["history_command"]), ""])

    text = join_preview(lines, "preview_breaks", "preview_widths") if web else "\n".join(lines)
    return text.rstrip() + "\n"


def _bound_rows(rows, is_current, limit):
    current_rows = [r for r in rows if is_current(r)]
    if len(rows) <= max(len(current_rows), limit):
        return rows, 0
    budget_hist = max(0, limit - len(current_rows))
    kept = []
    hist_seen = 0
    for row in rows:
        if is_current(row):
            kept.append(row)
        elif hist_seen < budget_hist:
            kept.append(row)
            hist_seen += 1
    return kept, len(rows) - len(kept)


def report(conn, task_id, project, *, language=None, journal=None, web=False):
    """Assemble a sourced decision and experiment report from all checkpoints of a task."""
    from . import artifact_shortlinks

    if language is not None and language not in LANGUAGES:
        raise MemoryError("Report language must be one of: en, ru")
    journal = journal or _Journal(conn, task_id, project)
    journal.preload(history=True)
    task_meta = _task_meta(conn, task_id, project)
    all_ids = journal.all_ids(history=True)
    current_ids = set(journal.all_ids(history=False))
    current_views = {cid: journal.view(cid) for cid in current_ids}

    # Historical superseded checkpoints never need full transitive recheck evaluation for report assembly.
    all_views = []
    for cid in all_ids:
        if cid in current_views:
            all_views.append(current_views[cid])
        else:
            pt = journal.get(cid)
            all_views.append(dict(pt, current=False, needs_recheck=False, recheck_reasons=[]))

    uris = list({s["reference"] for p in all_views for s in p["sources"]
                 if s["reference"].startswith("richi://artifact/")})
    short_map = artifact_shortlinks.existing_many(conn, uris) if uris else {}

    def decorate_point(point):
        annotated_sources = []
        for src in point["sources"]:
            copy_src = dict(src)
            if src["reference"] in short_map:
                copy_src["short_uri"] = short_map[src["reference"]]
            annotated_sources.append(copy_src)
        return dict(point, sources=annotated_sources)

    all_decorated = [decorate_point(p) for p in all_views]
    current_decorated = [p for p in all_decorated if p["current"]]
    heads_by_topic = {p["topic"]: p for p in current_decorated}

    active_decisions = [p for p in current_decorated
                        if not p["needs_recheck"] and p["status"] in {"accepted", "done"}]
    flagged_decisions = [p for p in current_decorated if p["needs_recheck"]]

    attempts = list(_attempts(all_decorated))
    all_failed = []
    failed_keys = ("id", "topic", "stage", "status", "summary", "why", "by",
                   "conditions", "created_at", "current", "reopen_reason", "confirmation")
    for p in attempts:
        if p["status"] not in {"rejected", "invalid", "inconclusive"}:
            continue
        head = heads_by_topic.get(p["topic"])
        resolved = None
        if head and head["id"] != p["id"]:
            resolved = {k: head[k] for k in ("id", "status", "summary", "reopen_reason") if k in head}
        slim_point = {k: p[k] for k in failed_keys if k in p}
        slim_point["sources"] = [_report_source(src) for src in p["sources"]]
        all_failed.append({"checkpoint": slim_point, "resolved_by": resolved})

    open_items = []
    for p in current_decorated:
        if p["status"] in UNFINISHED_STATUSES or p["needs_recheck"] or p.get("next_step") or p.get("revisit_when"):
            item = {k: p[k] for k in ("id", "topic", "stage", "status", "summary",
                                      "why", "by", "conditions", "next_step", "revisit_when", "needs_recheck",
                                      "recheck_reasons") if k in p}
            item["sources"] = [_report_source(src) for src in p["sources"]]
            open_items.append(item)

    all_measurements = []
    seen_measurements = set()
    for p in attempts:
        for src in p["sources"]:
            for row in src.get("measurements", ()):
                key = (p["id"], json.dumps(_report_source(src), sort_keys=True),
                       row["metric"], row["value"], row["unit"], row["sample"])
                if key in seen_measurements:
                    continue
                seen_measurements.add(key)
                entry = {"topic": p["topic"], "checkpoint_id": p["id"], "status": p["status"],
                         "current": p["current"], "metric": row["metric"], "value": row["value"],
                         "unit": row["unit"], "sample": row["sample"], **_report_source(src)}
                all_measurements.append(entry)

    dedup_sources = []
    seen_src_keys = set()
    current_src_keys = {
        (src["reference"], src.get("locator"), src.get("revision"), src.get("sha256"))
        for p in current_decorated for src in p["sources"]
    }
    for p in all_decorated:
        for src in p["sources"]:
            key = (src["reference"], src.get("locator"), src.get("revision"), src.get("sha256"))
            if key in seen_src_keys:
                continue
            seen_src_keys.add(key)
            dedup_sources.append(_report_source(src))

    unfinished_topics = sum(1 for p in current_decorated if p["status"] in UNFINISHED_STATUSES)
    recheck_topics = sum(1 for p in current_decorated if p["needs_recheck"])
    ready_to_close = bool(current_decorated) and unfinished_topics == 0 and recheck_topics == 0

    lang = language or _detect_language([task_meta["title"], *(p["summary"] for p in current_decorated),
                                         *(p["why"] for p in current_decorated)])
    counts = {
        "topics": len(current_decorated), "revisions": len(all_decorated),
        "accepted": sum(1 for p in current_decorated if p["status"] == "accepted"),
        "done": sum(1 for p in current_decorated if p["status"] == "done"),
        "rejected": sum(1 for p in attempts if p["status"] == "rejected"),
        "invalid": sum(1 for p in attempts if p["status"] == "invalid"),
        "inconclusive": sum(1 for p in attempts if p["status"] == "inconclusive"),
        "unfinished_topics": unfinished_topics, "needs_recheck": recheck_topics,
        "measurements": len(all_measurements), "sources": len(dedup_sources),
    }
    rejected_and_failed, failed_omitted = _bound_rows(
        all_failed, lambda r: r["checkpoint"]["current"], _REPORT_FAILED_LIMIT)
    measurements, measurements_omitted = _bound_rows(
        all_measurements, lambda r: r["current"], _REPORT_HISTORY_ROWS_LIMIT)
    bibliography, sources_omitted = _bound_rows(
        dedup_sources,
        lambda s: (s["reference"], s.get("locator"), s.get("revision"), s.get("sha256")) in current_src_keys,
        _REPORT_HISTORY_ROWS_LIMIT)

    payload = {
        "task": {"id": task_meta["id"], "title": task_meta["title"], "work_state": task_meta["work_state"],
                 "knowledge_state": task_meta["knowledge_state"], "verified_at": task_meta["verified_at"],
                 "decision_card": task_meta["decision_card"], "board": task_meta.get("board")},
        "project": project, "language": lang, "ready_to_close": ready_to_close, "counts": counts,
        "active_decisions": active_decisions, "flagged_decisions": flagged_decisions,
        "rejected_and_failed": rejected_and_failed, "rejected_and_failed_omitted": failed_omitted,
        "open_items": open_items, "measurements": measurements, "measurements_omitted": measurements_omitted,
        "sources": bibliography, "sources_omitted": sources_omitted,
    }
    if failed_omitted or measurements_omitted or sources_omitted:
        payload["history_command"] = shlex.join(_task_command(
            "list", task_id, *_option("--project", project), "--history", "--limit", "100"))
    payload["markdown"] = _render_report_markdown(payload, lang)
    if web:
        payload["preview_markdown"] = _render_report_markdown(payload, lang, web=True)
    return payload


def _managed_workspace_paths(settings):
    from . import artifact_workspace as workspace, cleanup
    from .errors import ArtifactError

    db = settings.database
    blocked = [db, *(Path(str(db) + s) for s in ("-wal", "-shm", "-journal")), db.parent / "artifacts",
               workspace.registry_path(), workspace.guard_path(settings),
               workspace.guard_path(settings).with_suffix(".inventory.lock"), workspace.journal_path(settings)]
    if getattr(settings, "data_dir", None) is not None:
        blocked.append(Path(settings.data_dir) / "artifacts")
    if getattr(settings, "config_file", None) is not None:
        blocked.append(Path(settings.config_file))
    try:
        if db.exists():
            blocked.append(cleanup.registry_dir(settings))
    except OSError:
        pass
    try:
        records = workspace.registry()
        for record in records.values():
            try:
                blocked.append(workspace.store_root(record))
            except (ArtifactError, KeyError, TypeError):
                continue
    except ArtifactError:
        pass
    return blocked


def write_report(output_path, payload, settings=None):
    """Write an assembled Markdown report to a new file outside the SQLite transaction."""
    from . import artifact_paths

    if not isinstance(output_path, str) or not output_path.strip() or "\x00" in output_path:
        raise MemoryError("Supply a non-empty output file path")
    raw = output_path.strip()
    separators = ("/", os.sep) if os.sep != "/" else ("/",)
    if raw.endswith(separators):
        raise MemoryError("Output path must name a file, not a directory: " + output_path)
    expanded = os.path.expanduser(raw)
    leaf = os.path.basename(expanded)
    if leaf in ("", ".", ".."):
        raise MemoryError("Output path must name a file, not a directory: " + output_path)
    # Resolve links before '..' so the validated directory is the one the caller selected.
    parent = Path(expanded).parent
    try:
        if not parent.is_dir():
            raise MemoryError("Output directory does not exist: " + str(parent))
        resolved = parent.resolve(strict=True) / leaf
    except (OSError, RuntimeError) as exc:
        raise MemoryError("Cannot verify output directory: " + str(exc)) from exc
    if settings is not None:
        db = settings.database.resolve()
        folded_name = artifact_paths.folded_spelling(resolved.name)
        folded_db = artifact_paths.folded_spelling(db.name)
        try:
            same_db_dir = os.path.samefile(resolved.parent, db.parent)
        except OSError:
            same_db_dir = resolved.parent == db.parent
        if same_db_dir and (folded_name == folded_db or folded_name.startswith((folded_db + "-", folded_db + "."))):
            raise MemoryError("Refusing to write report over workspace database files")
        try:
            if artifact_paths.intersects_managed(resolved, _managed_workspace_paths(settings)):
                raise MemoryError("Refusing to write report inside a managed workspace path")
        except OSError as exc:
            raise MemoryError("Cannot verify output path: " + str(exc)) from exc
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(resolved, flags, 0o600)
    except FileExistsError:
        raise MemoryError("Output file already exists: " + str(resolved)) from None
    except OSError as exc:
        raise MemoryError("Cannot create report file: " + str(exc)) from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload["markdown"])
    except BaseException:
        try:
            os.unlink(resolved)
        except OSError:
            pass
        raise
    return dict(payload, output=str(resolved))


def run(conn, args, checked_project, items, settings, api, *, defer_post=False):
    if args.action == "hook":
        from .checkpoint_data import hooks
        return hooks.run(conn, checked_project, args, items, settings.workspace,
                         open_journal=open_journal, skip_reason=skip_reason)
    project = args.project if args.project is not None else checked_project
    if not project:
        raise api.usage("Supply --project or global --project-path", "richi help checkpoint " + args.action)
    api.identifier(project, "project")
    api.identifier(args.task, "task")
    if getattr(args, "topic", None) is not None:
        api.identifier(args.topic, "topic")
    if args.action == "put":
        return {"results": [put(conn, args.task, project, item, api, settings) for item in items]}
    if args.action == "confirm":
        return confirm(conn, args.task, project, args.checkpoint, new_id=args.id,
                       by=args.by, reason=args.reason, review_token=args.review_token, settings=settings, api=api)
    if args.action == "list":
        return list_points(conn, args.task, project, history=args.history, topic=args.topic,
                           limit=args.limit, offset=args.offset)
    if args.action == "resume":
        if defer_post:
            return prepare_resume(conn, args.task, project, topic=args.topic)
        return resume(conn, args.task, project, topic=args.topic, settings=settings)
    if args.action == "diff":
        api.identifier(args.before, "before")
        api.identifier(args.after, "after")
        return diff_points(conn, args.task, project, args.before, args.after)
    if args.action == "impact":
        api.identifier(args.checkpoint, "checkpoint")
        return impact(conn, args.task, project, args.checkpoint)
    if args.action == "report":
        result = report(conn, args.task, project, language=args.language)
        if args.expected_sha256 is not None:
            digest = hashlib.sha256(result["markdown"].encode("utf-8")).hexdigest()
            if digest != args.expected_sha256.lower():
                raise CheckpointConflict("Checkpoint report changed. Review the current Markdown before publishing.")
        return result
    proposed = {}
    for pair in args.condition:
        key, sep, value = pair.partition("=")
        if not sep or key in proposed:
            raise api.usage("Use one --condition KEY=VALUE per distinct key", "richi help checkpoint check")
        proposed[key] = value
    return check(conn, args.task, project, args.topic, proposed)
