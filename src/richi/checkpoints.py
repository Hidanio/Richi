"""An append-only decision trail per project and task, inside the caller's transaction."""

from collections import deque
from decimal import Decimal, DecimalException
import difflib
import json
import os
from pathlib import Path
import re
import shlex
import time

from .checkpoint_index import INDEX, POINTS, PREFIX, STATUSES, current_points, scope_key, validate_store
from .entity_scope import entity_projects
from .errors import MemoryError

OPTIONAL_TEXT = {"next_step", "revisit_when", "reopen_reason"}
FIELDS = OPTIONAL_TEXT | {"id", "base", "branch_from", "topic", "stage", "status", "summary", "why", "by",
                          "sources", "experiment", "cleanup_experiment", "conditions", "depends_on"}
MAX_CHARS = 6000
MAX_TASK_TOPICS = 1000
LANGUAGES = ("en", "ru")
_DIFF_SCALARS = ("topic", "branch_from", "stage", "status", "summary", "why", "by", "experiment",
                 "cleanup_experiment", "next_step", "revisit_when", "reopen_reason")
_UNFINISHED_STATUSES = {"in_progress", "invalid", "inconclusive", "proposed"}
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


def _validate(journal, obj, settings, api, *, existing=None):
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
        if existing is not None:
            cleanup.validate_experiment_id(point["cleanup_experiment"])
        else:
            cleanup.verify_experiment(settings, point["cleanup_experiment"], project)
    _conditions(point.get("conditions", {}))
    deps = api.string_list(point.get("depends_on", []), "depends_on")
    if len(point.get("depends_on", [])) != len(deps):
        raise MemoryError("Duplicate dependency in depends_on")
    for dependency in deps:
        api.identifier(dependency, "depends_on")
    point["sources"] = api.sources(point.get("sources"))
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
        return dict(point, current=self.head(point["topic"]) == identity,
                    needs_recheck=bool(reasons), recheck_reasons=sorted(reasons))

    def append(self, point, api, *, confirmation=None):
        identity, topic = point["id"], point["topic"]
        old = self.find(identity)
        if old is not None:
            if point != {k: v for k, v in old.items() if k in FIELDS}:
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
        visited_deps = set()
        dep_stack = []
        for dependency in point.get("depends_on", ()):
            parent = self.get(dependency)
            if parent["topic"] == topic or self.head(parent["topic"]) != dependency:
                raise MemoryError("Use base for the same topic and depend on current checkpoints of other topics")
            dep_stack.append(dependency)
        while dep_stack:
            dep_id = dep_stack.pop()
            if dep_id in visited_deps:
                continue
            visited_deps.add(dep_id)
            anc = self.get(dep_id)
            if anc["topic"] == topic:
                raise MemoryError("Circular topic dependency on " + topic)
            dep_stack.extend(anc.get("depends_on", ()))

        previous = _page(self.conn, self.stream(None), 1)
        stamp = api.next_updated_at(self.get(previous[0])["created_at"] if previous else None)
        saved = dict(point, created_at=stamp, task_updated_at=self.task_revision,
                     evidence_revisions=_evidence(self.conn, self.project, point))
        if confirmation is not None:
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


def confirm(conn, task_id, project, checkpoint_id, *, new_id, by=None, reason=None, settings=None, api=None):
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
    candidate = {k: point[k] for k in FIELDS if k in point}
    candidate.update(id=new_id, base=checkpoint_id, by=by if by is not None else point["by"])
    if updated_deps:
        candidate["depends_on"] = updated_deps
    else:
        candidate.pop("depends_on", None)
    if reason is not None:
        candidate["reopen_reason"] = reason
    res = journal.append(_validate(journal, candidate, settings, api), api, confirmation=confirmation)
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
    unfinished = [p["topic"] for p in views if p["status"] in _UNFINISHED_STATUSES]
    recheck = [p["topic"] for p in views if p["needs_recheck"]]
    return {"topics": len(views), "ready_to_close": bool(views) and not unfinished and not recheck,
            "unfinished_topics": unfinished, "needs_recheck_topics": recheck}


def list_points(conn, task_id, project, *, history=False, topic=None, limit=20, offset=0, journal=None):
    journal = journal or _Journal(conn, task_id, project)
    identities = journal.ids(history, topic, limit + 1, offset)
    more = len(identities) > limit
    return dict(task=task_id, project=project, items=[journal.view(i) for i in identities[:limit]],
                has_more=more, next_offset=offset + limit if more else None)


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
    keys = ("id", "topic", "stage", "status", "summary", "why", "by", "created_at", "experiment",
            "cleanup_experiment", "next_step", "revisit_when", "reopen_reason", "needs_recheck")
    items = []
    for point in page["items"]:
        item = {k: point[k] for k in keys if k in point}
        source = point["sources"][0]
        item["source"] = {k: source[k] for k in ("reference", "locator", "revision", "sha256") if k in source}
        items.append(item)
    return dict(task=task_id, project=project, items=items, has_more=page["has_more"],
                read_more={"command": "checkpoint list", "task": task_id, "project": project})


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


def _verify_source_db(conn, project, point, source, schema):
    from . import artifact_objects as objects, artifact_shortlinks, artifact_workspace, artifacts
    from .errors import ArtifactError

    ref = source["reference"]
    info = {k: source[k] for k in ("reference", "label", "locator", "revision", "sha256", "type") if k in source}
    if artifacts.artifact_source(source):
        if schema < 6:
            info.update(source_kind="artifact", in_project=False, status="unavailable")
            return info
        store = artifact_workspace.metadata(conn, "artifact_store_uuid")
        try:
            uri = artifact_shortlinks.expand(conn, ref)
            entity, uid, path = objects.parse(uri, store)
        except ArtifactError:
            info.update(source_kind="artifact", in_project=False, status="unavailable")
            return info
        row = conn.execute(
            """SELECT EXISTS (SELECT 1 FROM artifact_projects p WHERE p.entity_id=v.entity_id AND p.project_id=:project),
                      f.sha256
               FROM artifact_versions v LEFT JOIN artifact_files f
                 ON f.entity_id=v.entity_id AND f.version_uid=v.version_uid AND f.path=:path
               WHERE v.entity_id=:entity AND v.version_uid=:uid AND v.closed=1
                 AND (:path IS NULL OR f.path IS NOT NULL)""",
            dict(project=project, entity=entity, uid=uid, path=path),
        ).fetchone()
        if row is None:
            info.update(source_kind="artifact", canonical_uri=uri, in_project=False, status="unavailable")
            return info
        in_project, stored_sha = bool(row[0]), row[1]
        expected_sha = source.get("sha256")
        if expected_sha and stored_sha != expected_sha:
            status = "digest_mismatch"
        elif not in_project:
            status = "outside_project"
        else:
            status = "verified"
        short = artifact_shortlinks.existing(conn, uri) if in_project else None
        info.update(source_kind="artifact", canonical_uri=uri, in_project=in_project, status=status)
        if short:
            info["short_uri"] = short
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


def _recovery_action(point, scratch, *, all_sources_available=True):
    if point["needs_recheck"] or not all_sources_available:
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


def _build_continuation(task_meta, project, items, settled, lang):
    task_id = task_meta["id"]
    commands = [
        shlex.join(["richi", "entry", "get", task_id]),
        shlex.join(["richi", "checkpoint", "list", task_id, "--project", project]),
    ]
    seen_cmds = set(commands)

    def add_cmd(argv):
        cmd = shlex.join(argv)
        if cmd not in seen_cmds:
            seen_cmds.add(cmd)
            commands.append(cmd)

    for item in items:
        point = item["checkpoint"]
        add_cmd(["richi", "checkpoint", "resume", task_id, "--project", project, "--topic", point["topic"]])
        add_cmd(["richi", "checkpoint", "list", task_id, "--project", project, "--topic", point["topic"], "--history"])
        if point.get("conditions"):
            cond_args = [s for k, v in sorted(point["conditions"].items()) for s in ("--condition", k + "=" + v)]
            add_cmd(["richi", "checkpoint", "check", task_id, "--project", project, "--topic", point["topic"], *cond_args])
        if "cleanup_experiment" in point:
            add_cmd(["richi", "cleanup", "report", point["cleanup_experiment"]])
        for src in item["verified_sources"]:
            if src["source_kind"] == "artifact" and src["status"] == "verified":
                target = src.get("short_uri") or src["canonical_uri"]
                is_file = src["canonical_uri"].rsplit("/versions/", 1)[-1].count("/") >= 1 or bool(src.get("sha256"))
                if is_file:
                    add_cmd(["richi", "artifact", "cat", target])
                else:
                    add_cmd(["richi", "artifact", "show", target, "--project", project])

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
    if settled:
        lines.extend(["", ("Действующие решения по другим темам (учитывай как контекст и ограничения):" if ru else
                           "Established decisions on other topics:")])
        settled_fmt = "- «{}» ({}, {}): {}" if ru else "- '{}' ({}, {}): {}"
        for p in settled[:8]:
            lines.append(settled_fmt.format(p["topic"], p["status"], p["id"], p["summary"]))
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
        if point["needs_recheck"] or point["status"] in _UNFINISHED_STATUSES:
            total += 1
    return total


def prepare_resume(conn, task_id, project, *, topic=None, journal=None):
    """Collect SQLite state for resume inside the caller's read transaction."""
    journal = journal or _Journal(conn, task_id, project)
    journal.preload(history=False)
    task_meta = _task_meta(conn, task_id, project)
    schema = conn.execute("PRAGMA user_version").fetchone()[0]
    all_heads = [journal.view(i) for i in journal.all_ids(history=False)]
    if topic is not None:
        selected = [p for p in all_heads if p["topic"] == topic]
        settled = [p for p in all_heads if p["topic"] != topic and not p["needs_recheck"]
                   and p["status"] in _SETTLED_STATUSES]
    else:
        selected = [p for p in all_heads if p["needs_recheck"] or p["status"] in _UNFINISHED_STATUSES]
        settled = [p for p in all_heads if not p["needs_recheck"] and p["status"] in _SETTLED_STATUSES]

    prepared = [{
        "point": point,
        "exp_state": _experiment_state(conn, project, point),
        "db_sources": [_verify_source_db(conn, project, point, src, schema) for src in point["sources"]],
    } for point in selected]
    return {"task_id": task_id, "project": project, "topic": topic, "task_meta": task_meta,
            "all_heads": all_heads, "settled": settled, "prepared": prepared}


def finish_resume(state, settings=None):
    """Complete filesystem scratch and worktree snapshot checks outside SQLite locks."""
    from . import cleanup, git_evidence

    project = state["project"]
    has_cleanup = any("cleanup_experiment" in row["point"] for row in state["prepared"])
    claims = cleanup.live_claims(settings) if (has_cleanup and settings is not None) else None
    cleanup_cache = {}
    deadline = time.monotonic() + 5.0 if (has_cleanup and settings is not None) else None
    snapshot_cache = {}
    snap_dir = git_evidence.snapshot_directory(settings.database) if settings is not None else None

    items = []
    for row in state["prepared"]:
        point = row["point"]
        scratch = (cleanup.recovery_state(settings, point["cleanup_experiment"], checked_project=project,
                                          claims=claims, cache=cleanup_cache, deadline=deadline)
                   if "cleanup_experiment" in point else None)
        verified_sources = []
        for src in row["db_sources"]:
            info = dict(src)
            wt_source = info.pop("_worktree_source", None)
            if wt_source is not None:
                if settings is None:
                    info["status"] = "unchecked"
                else:
                    snap_key = (wt_source.get("git", {}).get("snapshot"), wt_source.get("sha256"))
                    if snap_key not in snapshot_cache:
                        try:
                            git_evidence._snapshot(wt_source, snap_dir)
                            snapshot_cache[snap_key] = "verified"
                        except git_evidence.GitEvidenceError:
                            snapshot_cache[snap_key] = "unavailable"
                    info["status"] = snapshot_cache[snap_key]
            verified_sources.append(info)
        all_sources_ok = all(s["status"] in {"verified", "external", "unchecked"} for s in verified_sources)
        action = _recovery_action(point, scratch, all_sources_available=all_sources_ok)
        entry = {"topic": point["topic"], "checkpoint": point, "recovery_action": action,
                 "verified_sources": verified_sources, "all_sources_available": all_sources_ok}
        if row["exp_state"] is not None:
            entry["experiment_entry"] = row["exp_state"]
        if scratch is not None:
            entry["scratch"] = scratch
        items.append(entry)

    task_meta = state["task_meta"]
    all_heads = state["all_heads"]
    settled = state["settled"]
    texts = [task_meta["title"], *(p["summary"] for p in all_heads), *(p["why"] for p in all_heads)]
    lang = _detect_language(texts)
    settled_brief = [{k: p[k] for k in ("id", "topic", "stage", "status", "summary", "why", "by",
                                        "conditions", "created_at") if k in p}
                     for p in settled]
    return {
        "task": {"id": task_meta["id"], "title": task_meta["title"], "work_state": task_meta["work_state"],
                 "knowledge_state": task_meta["knowledge_state"], "board": task_meta.get("board")},
        "project": project, "topic": state["topic"],
        "resumable_count": len(items), "settled_count": len(settled),
        "items": items, "settled": settled_brief,
        "continuation": _build_continuation(task_meta, project, items, settled, lang),
    }


def resume(conn, task_id, project, *, topic=None, settings=None):
    """Inspect interrupted or invalidated task topics, surviving scratch state and verified sources."""
    return finish_resume(prepare_resume(conn, task_id, project, topic=topic), settings)


def _decimal_delta(before_value, after_value):
    if not isinstance(before_value, str) or not isinstance(after_value, str):
        return None
    b_txt, a_txt = before_value.strip(), after_value.strip()
    if len(b_txt) > 128 or len(a_txt) > 128:
        return None
    try:
        b, a = Decimal(b_txt), Decimal(a_txt)
        if not (b.is_finite() and a.is_finite()):
            return None
        diff = a - b
    except DecimalException:
        return None
    if diff == 0:
        return "0"
    if abs(diff.adjusted()) <= 24 and diff.as_tuple().exponent >= -24:
        text = format(diff, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".") or "0"
    else:
        text = str(diff.normalize())
    return ("+" + text) if diff > 0 and not text.startswith("+") else text


def _extract_measurements(point):
    return [{"metric": m["metric"], "value": m["value"], "unit": m["unit"], "sample": m["sample"],
             "reference": src["reference"], "locator": src.get("locator")}
            for src in point.get("sources", ()) for m in src.get("measurements", ())]


def _diff_measurements(before_point, after_point):
    before_rows = _extract_measurements(before_point)
    after_rows = _extract_measurements(after_point)
    paired_after_for_before = {}
    used_after = set()

    # Pass 1a: pair identical (metric, unit, sample, value) rows first so duplicates never steal exact matches.
    equal_buckets = {}
    for a_idx, a_row in enumerate(after_rows):
        equal_buckets.setdefault((a_row["metric"], a_row["unit"], a_row["sample"], a_row["value"]), deque()).append(a_idx)
    for b_idx, b_row in enumerate(before_rows):
        eq_bucket = equal_buckets.get((b_row["metric"], b_row["unit"], b_row["sample"], b_row["value"]))
        if eq_bucket:
            match_idx = eq_bucket.popleft()
            paired_after_for_before[b_idx] = match_idx
            used_after.add(match_idx)

    # Pass 1b: pair remaining exact (metric, unit, sample) matches in deterministic order.
    exact_buckets = {}
    for a_idx, a_row in enumerate(after_rows):
        if a_idx not in used_after:
            exact_buckets.setdefault((a_row["metric"], a_row["unit"], a_row["sample"]), deque()).append(a_idx)
    for b_idx, b_row in enumerate(before_rows):
        if b_idx in paired_after_for_before:
            continue
        bucket = exact_buckets.get((b_row["metric"], b_row["unit"], b_row["sample"]))
        if bucket:
            match_idx = bucket.popleft()
            paired_after_for_before[b_idx] = match_idx
            used_after.add(match_idx)

    # Pass 2: pair remaining unmatched rows by (metric, unit) only when unambiguous (1 before and 1 after).
    unmatched_before = {}
    for b_idx, b_row in enumerate(before_rows):
        if b_idx not in paired_after_for_before:
            unmatched_before.setdefault((b_row["metric"], b_row["unit"]), []).append(b_idx)
    unmatched_after = {}
    for a_idx, a_row in enumerate(after_rows):
        if a_idx not in used_after:
            unmatched_after.setdefault((a_row["metric"], a_row["unit"]), []).append(a_idx)
    for key, b_indices in unmatched_before.items():
        a_indices = unmatched_after.get(key, ())
        if len(b_indices) == 1 and len(a_indices) == 1:
            paired_after_for_before[b_indices[0]] = a_indices[0]
            used_after.add(a_indices[0])

    changes = []
    unchanged = 0
    for b_idx, b_row in enumerate(before_rows):
        match_idx = paired_after_for_before.get(b_idx)
        if match_idx is None:
            changes.append({"change": "removed", "metric": b_row["metric"], "unit": b_row["unit"],
                            "before": {"value": b_row["value"], "sample": b_row["sample"], "reference": b_row["reference"]},
                            "after": None, "delta": None})
            continue
        a_row = after_rows[match_idx]
        if b_row["value"] == a_row["value"] and b_row["sample"] == a_row["sample"]:
            unchanged += 1
            continue
        changes.append({
            "change": "changed", "metric": a_row["metric"], "unit": a_row["unit"],
            "before": {"value": b_row["value"], "sample": b_row["sample"], "reference": b_row["reference"]},
            "after": {"value": a_row["value"], "sample": a_row["sample"], "reference": a_row["reference"]},
            "delta": _decimal_delta(b_row["value"], a_row["value"]),
        })

    for a_idx, a_row in enumerate(after_rows):
        if a_idx not in used_after:
            changes.append({"change": "added", "metric": a_row["metric"], "unit": a_row["unit"], "before": None,
                            "after": {"value": a_row["value"], "sample": a_row["sample"], "reference": a_row["reference"]},
                            "delta": None})
    return changes, unchanged


def _source_summary(source):
    keys = ("reference", "label", "locator", "revision", "sha256", "type", "observed_at", "git")
    return {k: source[k] for k in keys if k in source}


def _diff_sources(before_point, after_point):
    before_by_ref = {}
    for src in before_point.get("sources", ()):
        before_by_ref.setdefault(src["reference"], []).append(_source_summary(src))
    after_by_ref = {}
    for src in after_point.get("sources", ()):
        after_by_ref.setdefault(src["reference"], []).append(_source_summary(src))

    added, removed, modified = [], [], []
    unchanged = 0
    for ref in sorted(set(before_by_ref) | set(after_by_ref)):
        b_list = before_by_ref.get(ref, [])
        a_list = after_by_ref.get(ref, [])
        if not b_list:
            added.extend(a_list)
        elif not a_list:
            removed.extend(b_list)
        elif b_list == a_list:
            unchanged += len(a_list)
        else:
            modified.append({"reference": ref, "before": b_list, "after": a_list})
    return {"added": added, "removed": removed, "modified": modified, "unchanged_count": unchanged}


def diff_points(conn, task_id, project, before_id, after_id, *, journal=None):
    """Compare two checkpoints in the same task and project without modifying state."""
    journal = journal or _Journal(conn, task_id, project)
    before = journal.view(before_id)
    after = journal.view(after_id)
    lineage = journal.lineage(before_id, after_id)

    field_changes = {}
    for field in _DIFF_SCALARS:
        b_val = before.get(field)
        a_val = after.get(field)
        if b_val != a_val:
            field_changes[field] = {"before": b_val, "after": a_val}

    b_cond = before.get("conditions", {})
    a_cond = after.get("conditions", {})
    condition_changes = {}
    unchanged_conditions = {}
    for key in sorted(set(b_cond) | set(a_cond)):
        if b_cond.get(key) != a_cond.get(key):
            kind = "added" if key not in b_cond else "removed" if key not in a_cond else "changed"
            condition_changes[key] = {"change": kind, "before": b_cond.get(key), "after": a_cond.get(key)}
        else:
            unchanged_conditions[key] = a_cond[key]

    measurement_changes, unchanged_measurements = _diff_measurements(before, after)
    source_changes = _diff_sources(before, after)
    b_deps = set(before.get("depends_on", ()))
    a_deps = set(after.get("depends_on", ()))
    b_reasons = set(before.get("recheck_reasons", ()))
    a_reasons = set(after.get("recheck_reasons", ()))

    return {
        "task": task_id, "project": project, "before": before, "after": after,
        "same_topic": before["topic"] == after["topic"], "lineage": lineage,
        "identical": (not field_changes and not condition_changes and not measurement_changes
                      and not source_changes["added"] and not source_changes["removed"]
                      and not source_changes["modified"] and b_deps == a_deps),
        "field_changes": field_changes, "condition_changes": condition_changes,
        "unchanged_conditions": unchanged_conditions, "measurement_changes": measurement_changes,
        "unchanged_measurements_count": unchanged_measurements, "source_changes": source_changes,
        "dependency_changes": {"added": sorted(a_deps - b_deps), "removed": sorted(b_deps - a_deps)},
        "validity_changes": {
            "current": {"before": before["current"], "after": after["current"]},
            "needs_recheck": {"before": before["needs_recheck"], "after": after["needs_recheck"]},
            "recheck_reasons": {"added": sorted(a_reasons - b_reasons), "removed": sorted(b_reasons - a_reasons)},
        },
    }


def _parse_artifact_ref(conn, ref, store, schema):
    from . import artifact_objects as objects, artifact_shortlinks
    from .errors import ArtifactError

    if schema < 6 or not store or not isinstance(ref, str):
        return None
    if not ref.startswith(("richi://artifact/", artifact_shortlinks.PREFIX)):
        return None
    try:
        uri = artifact_shortlinks.expand(conn, ref)
        entity, uid, path = objects.parse(uri, store)
    except ArtifactError:
        return None
    return entity, uid, path, uri


def _artifact_keys_overlap(left, right):
    if left is None or right is None:
        return False
    return left[0] == right[0] and left[1] == right[1] and (
        left[2] is None or right[2] is None or left[2] == right[2]
    )


def _matching_references(conn, target_refs, candidate_refs, store, schema):
    target_set = set(target_refs)
    target_artifacts = [p for p in (_parse_artifact_ref(conn, ref, store, schema) for ref in target_set) if p is not None]
    matched, seen = [], set()
    for ref in candidate_refs:
        if not isinstance(ref, str) or ref in seen:
            continue
        if ref in target_set:
            seen.add(ref)
            matched.append(ref)
            continue
        cand_art = _parse_artifact_ref(conn, ref, store, schema)
        if cand_art is not None and any(_artifact_keys_overlap(t_art, cand_art) for t_art in target_artifacts):
            seen.add(ref)
            matched.append(cand_art[3])
    return sorted(set(matched))


def _related_project_records(conn, project, task_id, target, limit=25):
    from . import artifact_shortlinks, artifact_workspace

    schema = conn.execute("PRAGMA user_version").fetchone()[0]
    store = artifact_workspace.metadata(conn, "artifact_store_uuid") if schema >= 6 else None
    artifact_refs = set()
    artifact_keys = []
    entry_source_refs = set()
    for src in target.get("sources", ()):
        ref = src["reference"]
        if ref.startswith("entry:") and ref != "entry:" + task_id:
            entry_source_refs.add(ref)
            continue
        parsed = _parse_artifact_ref(conn, ref, store, schema)
        if parsed is not None:
            artifact_refs.add(parsed[3])
            artifact_keys.append(parsed)
        elif ref.startswith("richi://artifact/"):
            artifact_refs.add(ref)

    exp_id = target.get("experiment")
    exp_ref = "entry:" + exp_id if exp_id else None
    all_entry_refs = set(entry_source_refs)
    if exp_ref:
        all_entry_refs.add(exp_ref)

    found = []
    seen = set()

    def add(ref, kind, title, state, relation, *, in_project=True):
        key = (ref, relation)
        if key not in seen:
            seen.add(key)
            found.append({"ref": ref, "kind": kind, "title": title, "knowledge_state": state,
                          "relation": relation, "in_project": in_project})

    if all_entry_refs or artifact_refs:
        needles = set()
        for eref in all_entry_refs:
            needles.add(json.dumps(eref, ensure_ascii=False)[1:-1])
            needles.add(json.dumps(eref, ensure_ascii=True)[1:-1])
        for _, uid, _, _ in artifact_keys:
            needles.add(uid)
        for uri in artifact_refs:
            parts = uri.split("/")
            needles.add("/".join(parts[:7]) if len(parts) >= 7 else uri)
        if schema >= 6 and artifact_refs:
            short_map = artifact_shortlinks.existing_many(conn, list(artifact_refs))
            needles.update(short_map.values())
            for _, uid, _, uri in artifact_keys:
                ver_uri = "/".join(uri.split("/")[:7])
                short_ver = artifact_shortlinks.existing(conn, ver_uri)
                if short_ver:
                    needles.add(short_ver)

        needle_list = sorted(n for n in needles if n)
        sql = ("SELECT e.id, e.kind, e.title, e.knowledge_state, e.sources "
               "FROM entry_projects p JOIN entries e ON e.id=p.entry_id "
               "WHERE p.project_id=? AND e.id<>? AND e.knowledge_state<>'superseded' AND e.sources<>'[]'")
        params = [project, task_id]
        if 1 <= len(needle_list) <= 200:
            sql += " AND (" + " OR ".join("instr(e.sources, ?)>0" for _ in needle_list) + ")"
            params.extend(needle_list)
        sql += " ORDER BY e.updated_at DESC"
        for entry_id, kind, title, state, raw_sources in conn.execute(sql, params):
            if exp_id and entry_id == exp_id:
                continue
            refs = [s.get("reference") for s in json.loads(raw_sources or "[]") if isinstance(s, dict)]
            ref_set = {r for r in refs if isinstance(r, str)}
            if exp_ref and exp_ref in ref_set:
                add("entry:" + entry_id, kind, title, state, "cites_experiment", in_project=True)
            other_entries = entry_source_refs - ({exp_ref} if exp_ref else set())
            if other_entries and other_entries.intersection(ref_set):
                if "entry:" + entry_id not in other_entries:
                    add("entry:" + entry_id, kind, title, state, "shares_entry_source", in_project=True)
            if artifact_refs and _matching_references(conn, artifact_refs, ref_set, store, schema):
                add("entry:" + entry_id, kind, title, state, "shares_artifact_source", in_project=True)

    if schema >= 2 and all_entry_refs:
        for anchor_ref in sorted(all_entry_refs):
            edges = conn.execute(
                "SELECT id, kind, from_ref, to_ref FROM graph_edges "
                "WHERE (from_ref=? OR to_ref=?) AND knowledge_state<>'superseded' ORDER BY updated_at DESC",
                (anchor_ref, anchor_ref),
            )
            for _, edge_kind, from_ref, to_ref in edges:
                peer = to_ref if from_ref == anchor_ref else from_ref
                if peer == "entry:" + task_id or peer in all_entry_refs or peer.startswith("project:"):
                    continue
                if peer.startswith("entry:"):
                    row = conn.execute(
                        "SELECT e.kind, e.title, e.knowledge_state FROM entry_projects p "
                        "JOIN entries e ON e.id=p.entry_id "
                        "WHERE p.project_id=? AND p.entry_id=? AND e.knowledge_state<>'superseded'",
                        (project, peer[6:]),
                    ).fetchone()
                    if row is not None:
                        add(peer, row[0], row[1], row[2], "graph_edge:" + edge_kind, in_project=True)
                elif peer.startswith("entity:"):
                    row = conn.execute(
                        "SELECT kind, title, knowledge_state FROM entities "
                        "WHERE id=? AND knowledge_state<>'superseded'",
                        (peer[7:],),
                    ).fetchone()
                    if row is None:
                        continue
                    ent_kind, ent_title, ent_state = row
                    if ent_kind in {"artifact", "concept", "tool"}:
                        scoped_all = entity_projects(conn, peer, ent_kind, ["confirmed", "hypothesis"])
                        if project not in scoped_all:
                            continue
                        routable = project in entity_projects(conn, peer, ent_kind, ["confirmed"])
                    else:
                        linked = conn.execute(
                            "SELECT 1 FROM graph_edges WHERE knowledge_state<>'superseded' "
                            "AND ((from_ref=? AND to_ref=?) OR (to_ref=? AND from_ref=?)) LIMIT 1",
                            (peer, "project:" + project, peer, "project:" + project),
                        ).fetchone()
                        if not linked:
                            continue
                        routable = False
                    add(peer, ent_kind, ent_title, ent_state, "graph_edge:" + edge_kind, in_project=routable)

    omitted = max(0, len(found) - limit)
    return found[:limit], omitted


def _topological_topics(target, target_head, affected, all_views):
    """Order affected current topics upstream-first so each revised topic can depend on updated heads."""
    affected_current = [row for row in affected if row["checkpoint"]["current"]]
    by_topic = {item["checkpoint"]["topic"]: item["checkpoint"] for item in affected_current}
    if target_head is not None and (
        target_head["status"] in _UNFINISHED_STATUSES
        or target_head["needs_recheck"]
        or (target["current"] and target["status"] == "rejected")
    ):
        by_topic[target_head["topic"]] = target_head

    topics = sorted(by_topic)
    deps_by_topic = {t: set() for t in topics}
    for topic, point in by_topic.items():
        for dep_id in point.get("depends_on", ()):
            dep_view = all_views.get(dep_id)
            if dep_view is not None:
                dep_topic = dep_view["topic"]
                if dep_topic in by_topic and dep_topic != topic:
                    deps_by_topic[topic].add(dep_topic)
    for row in affected:
        chain = row["chain"]
        for prev_id, next_id in zip(chain, chain[1:]):
            prev_view = all_views.get(prev_id)
            next_view = all_views.get(next_id)
            if prev_view is not None and next_view is not None:
                p_topic, n_topic = prev_view["topic"], next_view["topic"]
                if p_topic in by_topic and n_topic in by_topic and p_topic != n_topic:
                    deps_by_topic[n_topic].add(p_topic)

    ordered = []
    ready = sorted(t for t, parents in deps_by_topic.items() if not parents)
    remaining = set(topics)
    while ready:
        current = ready.pop(0)
        if current not in remaining:
            continue
        remaining.remove(current)
        ordered.append({"topic": current, "checkpoint_id": by_topic[current]["id"],
                        "status": by_topic[current]["status"]})
        newly_ready = False
        for other in sorted(remaining):
            if current in deps_by_topic[other]:
                deps_by_topic[other].discard(current)
                if not deps_by_topic[other]:
                    ready.append(other)
                    newly_ready = True
        if newly_ready:
            ready.sort()
    for rest in sorted(remaining):
        ordered.append({"topic": rest, "checkpoint_id": by_topic[rest]["id"],
                        "status": by_topic[rest]["status"]})
    return ordered


def _ancestor_ids(target, all_views):
    ancestors = []
    cursor = target.get("base")
    seen = {target["id"]}
    while cursor is not None and cursor not in seen and cursor in all_views:
        seen.add(cursor)
        ancestors.append(cursor)
        cursor = all_views[cursor].get("base")
    return ancestors


def impact(conn, task_id, project, checkpoint_id, *, journal=None):
    """Trace direct and transitive dependents of an erroneous, replaced or hypothetical checkpoint."""
    from . import artifact_workspace

    journal = journal or _Journal(conn, task_id, project)
    journal.preload(history=True)
    target = journal.view(checkpoint_id)
    task_meta = _task_meta(conn, task_id, project)

    all_ids = journal.all_ids(history=True)
    all_views = {cid: journal.view(cid) for cid in all_ids}
    reverse_deps = {}
    for cid in reversed(all_ids):
        point = all_views[cid]
        for parent_id in point.get("depends_on", ()):
            reverse_deps.setdefault(parent_id, []).append(cid)

    ancestors = _ancestor_ids(target, all_views)
    target_lineage = {checkpoint_id} | set(ancestors)

    chains = {}
    queue = deque([checkpoint_id])
    while queue:
        current_id = queue.popleft()
        base_chain = chains.get(current_id, [checkpoint_id])
        for child_id in reverse_deps.get(current_id, ()):
            if child_id in target_lineage or child_id in chains:
                continue
            chains[child_id] = base_chain + [child_id]
            queue.append(child_id)

    if ancestors:
        anc_chains = {}
        anc_queue = deque()
        for anc_id in ancestors:
            anc_queue.append(anc_id)
        while anc_queue:
            current_id = anc_queue.popleft()
            base_chain = anc_chains.get(current_id, [current_id])
            for child_id in reverse_deps.get(current_id, ()):
                if child_id in target_lineage or child_id in chains or child_id in anc_chains:
                    continue
                anc_chains[child_id] = base_chain + [child_id]
                anc_queue.append(child_id)
        # Keep only unmigrated ancestor dependency chains that still reach a current checkpoint.
        keep_anc = {cid for cid in anc_chains if all_views[cid]["current"]}
        reverse_walk = deque(keep_anc)
        while reverse_walk:
            cid = reverse_walk.popleft()
            for prev_id in anc_chains[cid][1:-1]:
                if prev_id not in keep_anc and prev_id in anc_chains:
                    keep_anc.add(prev_id)
                    reverse_walk.append(prev_id)
        for cid in keep_anc:
            chains[cid] = anc_chains[cid]

    affected_ids = set(chains)
    affected = []
    for cid in all_ids:
        if cid not in chains:
            continue
        view = all_views[cid]
        chain = chains[cid]
        head_id = journal.head(view["topic"])
        topic_migrated = not view["current"] and head_id not in affected_ids and head_id not in target_lineage
        active_risk = view["current"] and view["status"] in {"accepted", "done", "in_progress", "proposed"}
        affected.append({"checkpoint": view, "distance": len(chain) - 1, "chain": chain,
                         "active_risk": active_risk, "topic_migrated": topic_migrated})
    affected.sort(key=lambda row: (not row["checkpoint"]["current"], row["distance"], row["checkpoint"]["topic"]))

    topic_replacements = []
    if not target["current"]:
        topic_history = [all_views[cid] for cid in reversed(journal.all_ids(history=True, topic=target["topic"]))]
        seen_target = False
        for item in topic_history:
            if item["id"] == checkpoint_id:
                seen_target = True
                continue
            if seen_target:
                topic_replacements.append({k: item[k] for k in ("id", "stage", "status", "summary",
                                                                "why", "created_at", "current")})

    schema = conn.execute("PRAGMA user_version").fetchone()[0]
    store = artifact_workspace.metadata(conn, "artifact_store_uuid") if schema >= 6 else None
    card = task_meta.get("decision_card")
    card_impact = None
    if card is not None:
        evidence_points = [target, *(all_views[aid] for aid in ancestors)]
        target_refs = {s["reference"] for pt in evidence_points for s in pt.get("sources", ())}
        for pt in evidence_points:
            if "experiment" in pt:
                target_refs.add("entry:" + pt["experiment"])
        card_refs = [stmt["reference"] for stmt in (*card.get("observations", ()), card.get("recommendation"), card.get("decision"))
                     if isinstance(stmt, dict) and stmt.get("reference")]
        shared = _matching_references(conn, target_refs, card_refs, store, schema)
        erroneous = target["status"] in {"invalid", "rejected"} or not target["current"] or target["needs_recheck"]
        needs_review = bool(shared and erroneous) or (
            target["current"] and target["status"] == "invalid" and card["decision"]["status"] == "accepted"
        )
        card_impact = {"decision_status": card["decision"]["status"], "question": card["question"],
                       "shared_references": shared, "needs_review": needs_review}

    related, related_omitted = _related_project_records(conn, project, task_id, target)
    affected_current = [row for row in affected if row["checkpoint"]["current"]]
    erroneous_state = (target["status"] in {"invalid", "rejected"}
                       or not target["current"] or target["needs_recheck"])
    target_head = all_views.get(journal.head(target["topic"]))

    return {
        "task": task_id, "project": project, "target": target,
        "mode": "erroneous_or_stale" if erroneous_state else "what_if",
        "topic_replacements": topic_replacements, "affected_checkpoints": affected,
        "counts": {"total_affected": len(affected), "current_affected": len(affected_current),
                   "active_risk": sum(1 for row in affected if row["active_risk"]),
                   "migrated_historical": sum(1 for row in affected if row["topic_migrated"]),
                   "related_records": len(related)},
        "remediation_order": _topological_topics(target, target_head, affected, all_views),
        "task_decision_card": card_impact, "related_records": related, "related_records_omitted": related_omitted,
    }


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


def _render_report_markdown(data, lang, *, web=False):
    ru = lang == "ru"
    task = data["task"]
    counts = data["counts"]
    lines = [
        "# {}: {}".format("Итоговый отчёт по решениям задачи" if ru else "Task decision report",
                          _md_inline(task["title"] or task["id"])),
        "",
    ]
    if ru:
        lead = "Задача {} в проекте {} содержит {} {} ({} {}).".format(
            _md_code(task["id"]), _md_code(data["project"]),
            counts["topics"], _ru_plural(counts["topics"], "тему", "темы", "тем"),
            counts["revisions"], _ru_plural(counts["revisions"], "запись в журнале", "записи в журнале", "записей в журнале"))
        verdict = ("Все текущие выводы согласованы со своими источниками; незавершённых и требующих перепроверки тем нет."
                   if data["ready_to_close"] else
                   ("Отчёт содержит открытые или требующие перепроверки выводы "
                    "(требуют перепроверки: {}, не завершены: {}). Проверьте их перед закрытием задачи.").format(
                        counts["needs_recheck"], counts["unfinished_topics"]))
    else:
        lead = "Task {} in project {} records {} {} across {} {}.".format(
            _md_code(task["id"]), _md_code(data["project"]),
            counts["topics"], "topic" if counts["topics"] == 1 else "topics",
            counts["revisions"], "checkpoint" if counts["revisions"] == 1 else "checkpoints")
        verdict = ("All current topic conclusions match their pinned evidence, with no unfinished or invalidated topics."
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
        lines.append("- **{}:** {}".format("Вопрос" if ru else "Question", _md_bullet(card["question"])))
        status_txt = _md_inline(dec["status"])
        if dec.get("text"):
            lines.append("- **{} ({}, {}):** {}".format(
                "Решение" if ru else "Decision", status_txt, _md_inline(dec.get("by", "—")), _md_bullet(dec["text"])))
        else:
            lines.append("- **{}:** {}".format("Статус" if ru else "Status", status_txt))
        if card.get("reconsider_when"):
            lines.append("- **{}:** {}".format("Когда пересмотреть" if ru else "Reconsider when",
                                               _md_bullet(card["reconsider_when"])))
        lines.append("")

    if data["flagged_decisions"]:
        lines.append("## {}".format("Требуют перепроверки" if ru else "Conclusions requiring recheck"))
        lines.append("")
        for p in data["flagged_decisions"]:
            reasons = ", ".join(_md_inline(r) for r in p["recheck_reasons"])
            lines.append("- **{}** ({}, {}): {} — *{}: {}*".format(
                _md_inline(p["topic"]), _md_code(p["id"]), _md_code(p["status"]),
                _md_inline(p["summary"]), "причины" if ru else "reasons", reasons))
        lines.append("")

    lines.append("## {}".format("Действующие выводы по темам" if ru else "Current decisions by topic"))
    lines.append("")
    if not data["active_decisions"]:
        lines.append("_{}_".format("Подтверждённых действующих решений пока нет." if ru
                                   else "No settled topic decisions recorded yet."))
        lines.append("")
    for p in data["active_decisions"]:
        lines.append("### {} ({}, {})".format(_md_inline(p["topic"]), _md_code(p["status"]), _md_code(p["id"])))
        lines.append("")
        lines.append(re.sub(r"\r\n|\r", "\n", p["summary"]).strip())
        lines.append("")
        lines.append("- **{}:** {}".format("Основание" if ru else "Why", _md_bullet(p["why"])))
        lines.append("- **{}:** {} · {}".format("Автор и этап" if ru else "Author & stage",
                                                _md_inline(p["by"]), _md_inline(p["stage"])))
        if p.get("conditions"):
            cond = ", ".join(_md_code("{}={}".format(k, v)) for k, v in sorted(p["conditions"].items()))
            lines.append("- **{}:** {}".format("Условия применимости" if ru else "Conditions", cond))
        if p.get("revisit_when"):
            lines.append("- **{}:** {}".format("Когда пересмотреть" if ru else "Reconsider when",
                                               _md_bullet(p["revisit_when"])))
        cites = ", ".join(_md_code(s.get("short_uri") or s["reference"]) for s in p["sources"])
        lines.append("- **{}:** {}".format("Источники" if ru else "Sources", cites))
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
                _md_inline(p["topic"]), _md_code(p["id"]), _md_code(p["status"]), _md_inline(p["by"]),
                _md_inline(p["summary"]), _md_inline(p["why"]),
                "условия" if ru else "conditions", cond))
            if item.get("resolved_by"):
                res = item["resolved_by"]
                lines.append("  - *{}:* {} ({}) — {}".format(
                    "Дальнейший ход темы" if ru else "Later outcome on topic",
                    _md_code(res["id"]), _md_code(res["status"]),
                    _md_inline(res.get("reopen_reason") or res["summary"])))
        if data.get("rejected_and_failed_omitted"):
            omitted_n = data["rejected_and_failed_omitted"]
            lines.extend(["", "_{}_".format(
                "Скрыто более ранних исторических попыток: {} (доступны через richi checkpoint list --history).".format(omitted_n)
                if ru else "{} earlier historical failed attempts omitted (read via richi checkpoint list --history).".format(omitted_n))])
        lines.append("")

    if data["measurements"]:
        lines.append("## {}".format("Сводная таблица измерений" if ru else "Consolidated measurements"))
        lines.append("")
        if web:
            # Authored tables can have the same header. Identify only the generated one.
            data["measurement_table_line"] = sum(line.count("\n") + 1 for line in lines)
        lines.append("| Метрика | Значение | Выборка | Тема и точка | Источник |" if ru
                     else "| Metric | Value | Sample | Topic & checkpoint | Source |")
        lines.append("|---|---|---|---|---|")
        for row in data["measurements"]:
            src = row.get("short_uri") or row["reference"]
            if row.get("locator"):
                src = "{} ({})".format(src, row["locator"])
            state_note = "" if row["current"] else (" [история]" if ru else " [historical]")
            if web:
                row["display_source"] = src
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
            parts = ["**{}** ({}, {})".format(_md_inline(item["topic"]), _md_code(item["id"]), _md_code(item["status"]))]
            if item.get("next_step"):
                parts.append("{}: {}".format("следующий шаг" if ru else "next step", _md_inline(item["next_step"])))
            if item.get("revisit_when"):
                parts.append("{}: {}".format("пересмотреть при" if ru else "reconsider when", _md_inline(item["revisit_when"])))
            if item.get("needs_recheck"):
                parts.append("{}: {}".format("перепроверить" if ru else "recheck",
                                             ", ".join(_md_inline(r) for r in item["recheck_reasons"])))
            lines.append("- " + " — ".join(parts))
        lines.append("")

    if data["sources"]:
        lines.append("## {}".format("Источники" if ru else "Sources"))
        lines.append("")
        for idx, src in enumerate(data["sources"], 1):
            label = src.get("short_uri") or src["reference"]
            extra = [_md_inline(src[k]) for k in ("reference", "label", "locator", "revision")
                     if src.get(k) and (k != "reference" or src.get("short_uri"))]
            if src.get("sha256"):
                extra.append("sha256:" + src["sha256"][:16])
            lines.append("{}. {}{}".format(idx, _md_code(label), " — " + " · ".join(extra) if extra else ""))
        if data.get("sources_omitted"):
            omitted_s = data["sources_omitted"]
            lines.extend(["", "_{}_".format("Скрыто более ранних исторических источников: {}.".format(omitted_s) if ru
                                            else "{} earlier historical sources omitted.".format(omitted_s))])
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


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

    all_failed = []
    failed_keys = ("id", "topic", "stage", "status", "summary", "why", "by",
                   "conditions", "created_at", "current", "reopen_reason")
    for p in all_decorated:
        if p["status"] not in {"rejected", "invalid", "inconclusive"}:
            continue
        head = heads_by_topic.get(p["topic"])
        resolved = None
        if head and head["id"] != p["id"]:
            resolved = {k: head[k] for k in ("id", "status", "summary", "reopen_reason") if k in head}
        slim_point = {k: p[k] for k in failed_keys if k in p}
        all_failed.append({"checkpoint": slim_point, "resolved_by": resolved})

    open_items = []
    for p in current_decorated:
        if p["status"] in _UNFINISHED_STATUSES or p["needs_recheck"] or p.get("next_step") or p.get("revisit_when"):
            item = {k: p[k] for k in ("id", "topic", "stage", "status", "summary",
                                      "next_step", "revisit_when", "needs_recheck", "recheck_reasons") if k in p}
            open_items.append(item)

    all_measurements = []
    seen_measurements = set()
    for p in all_decorated:
        for src in p["sources"]:
            for row in src.get("measurements", ()):
                key = (p["id"], src["reference"], src.get("locator"),
                       row["metric"], row["value"], row["unit"], row["sample"])
                if key in seen_measurements:
                    continue
                seen_measurements.add(key)
                entry = {"topic": p["topic"], "checkpoint_id": p["id"], "status": p["status"],
                         "current": p["current"], "metric": row["metric"], "value": row["value"],
                         "unit": row["unit"], "sample": row["sample"], "reference": src["reference"]}
                if "short_uri" in src:
                    entry["short_uri"] = src["short_uri"]
                if "locator" in src:
                    entry["locator"] = src["locator"]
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
            dedup_sources.append({k: src[k] for k in ("reference", "short_uri", "label", "locator",
                                                      "revision", "sha256", "type") if k in src})

    unfinished_topics = sum(1 for p in current_decorated if p["status"] in _UNFINISHED_STATUSES)
    recheck_topics = sum(1 for p in current_decorated if p["needs_recheck"])
    ready_to_close = bool(current_decorated) and unfinished_topics == 0 and recheck_topics == 0

    lang = language or _detect_language([task_meta["title"], *(p["summary"] for p in current_decorated),
                                         *(p["why"] for p in current_decorated)])
    counts = {
        "topics": len(current_decorated), "revisions": len(all_decorated),
        "accepted": sum(1 for p in current_decorated if p["status"] == "accepted"),
        "done": sum(1 for p in current_decorated if p["status"] == "done"),
        "rejected": sum(1 for p in all_decorated if p["status"] == "rejected"),
        "invalid": sum(1 for p in all_decorated if p["status"] == "invalid"),
        "inconclusive": sum(1 for p in all_decorated if p["status"] == "inconclusive"),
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
    payload["markdown"] = _render_report_markdown(payload, lang, web=web)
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
    abs_target = Path(os.path.abspath(expanded))
    parent = abs_target.parent
    if not parent.is_dir():
        raise MemoryError("Output directory does not exist: " + str(parent))
    resolved = parent.resolve() / abs_target.name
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
        fd = os.open(resolved, flags, 0o644)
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
                       by=args.by, reason=args.reason, settings=settings, api=api)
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
        return report(conn, args.task, project, language=args.language)
    proposed = {}
    for pair in args.condition:
        key, sep, value = pair.partition("=")
        if not sep or key in proposed:
            raise api.usage("Use one --condition KEY=VALUE per distinct key", "richi help checkpoint check")
        proposed[key] = value
    return check(conn, args.task, project, args.topic, proposed)
