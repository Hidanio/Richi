"""An append-only decision trail per project and task, inside the caller's transaction."""

from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import shlex

from .errors import MemoryError

PREFIX = "checkpoint:v1:"
POINTS = PREFIX + "point:"
STATUSES = {"proposed", "accepted", "rejected", "in_progress", "done", "inconclusive", "invalid"}
OPTIONAL_TEXT = {"next_step", "revisit_when", "reopen_reason"}
FIELDS = OPTIONAL_TEXT | {"id", "base", "topic", "stage", "status", "summary", "why", "by",
                          "sources", "experiment", "cleanup_experiment", "conditions", "depends_on"}
MAX_CHARS = 6000
LANGUAGES = ("en", "ru")
_DIFF_SCALARS = ("topic", "stage", "status", "summary", "why", "by", "experiment",
                 "cleanup_experiment", "next_step", "revisit_when", "reopen_reason")
_UNFINISHED_STATUSES = {"in_progress", "invalid", "inconclusive", "proposed"}
_SETTLED_STATUSES = {"accepted", "rejected", "done"}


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
    from . import artifacts, cleanup, git_evidence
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
    if "cleanup_experiment" in point:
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
        while cursor is not None and cursor not in seen and len(seen) < 10000:
            if cursor == before_id:
                return "ancestor"
            seen.add(cursor)
            cursor = self.get(cursor).get("base")
        cursor = before.get("base")
        seen = {before_id}
        while cursor is not None and cursor not in seen and len(seen) < 10000:
            if cursor == after_id:
                return "reverse_ancestor"
            seen.add(cursor)
            cursor = self.get(cursor).get("base")
        return "divergent"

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
            "cleanup_experiment", "next_step", "revisit_when", "reopen_reason", "needs_recheck")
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


def _verify_source(conn, project, point, source, settings, schema):
    from . import artifact_objects as objects, artifact_shortlinks, artifact_workspace, git_evidence
    from .errors import ArtifactError

    ref = source["reference"]
    info = {k: source[k] for k in ("reference", "label", "locator", "revision", "sha256", "type") if k in source}
    if ref.startswith(("richi://artifact/", artifact_shortlinks.PREFIX)):
        if schema < 6:
            info.update(source_kind="artifact", status="unavailable")
            return info
        store = artifact_workspace.metadata(conn, "artifact_store_uuid")
        try:
            uri = artifact_shortlinks.expand(conn, ref)
            entity, uid, path = objects.parse(uri, store)
        except ArtifactError:
            info.update(source_kind="artifact", status="unavailable")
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
            info.update(source_kind="artifact", canonical_uri=uri, status="unavailable")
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
            info.update(source_kind="entry", entry_id=entry_id, status="unavailable")
            return info
        if state == "superseded":
            status = "superseded"
        elif expected and revision != expected:
            status = "changed"
        else:
            status = "verified"
        info.update(source_kind="entry", entry_id=entry_id, current_revision=revision,
                    recorded_revision=expected, status=status)
        return info
    if source.get("git", {}).get("mode") == "worktree":
        if settings is None:
            info.update(source_kind="worktree_snapshot", status="unchecked")
            return info
        try:
            git_evidence._snapshot(source, git_evidence.snapshot_directory(settings.database))
            status = "verified"
        except git_evidence.GitEvidenceError:
            status = "unavailable"
        info.update(source_kind="worktree_snapshot", status=status)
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
                if target.rsplit("/versions/", 1)[-1].count("/") >= 1 or src.get("sha256"):
                    add_cmd(["richi", "artifact", "cat", target, "--project", project])
                else:
                    add_cmd(["richi", "artifact", "show", target, "--project", project])

    if lang == "ru":
        lines = [
            "Продолжи исследование по задаче {} в проекте {} ({}).".format(task_id, project, task_meta["title"]),
            "Сохранённые контрольные точки — свидетельства прошлых проверок, а не разрешение выполнять старые команды без сверки.",
        ]
        if items:
            lines.append("")
            lines.append("Темы для продолжения:")
            for item in items:
                p = item["checkpoint"]
                lines.append("- Тема «{}» (точка {}, статус {}, действие {}): {}".format(
                    p["topic"], p["id"], p["status"], item["recovery_action"], p["summary"]))
                lines.append("  Основание: {}".format(p["why"]))
                if p.get("conditions"):
                    cond_txt = ", ".join("{}={}".format(k, v) for k, v in sorted(p["conditions"].items()))
                    lines.append("  Условия: {}".format(cond_txt))
                if p.get("recheck_reasons"):
                    lines.append("  Требует перепроверки: {}".format(", ".join(p["recheck_reasons"])))
                if item.get("scratch") and item["scratch"]["status"] != "unchecked":
                    lines.append("  Временные файлы эксперимента ({}): {}".format(
                        p["cleanup_experiment"], item["scratch"]["status"]))
                if p.get("next_step"):
                    lines.append("  Следующий вопрос / шаг: {}".format(p["next_step"]))
                if p.get("revisit_when"):
                    lines.append("  Условие пересмотра: {}".format(p["revisit_when"]))
        if settled:
            lines.append("")
            lines.append("Действующие решения по другим темам (учитывай как контекст и ограничения):")
            for p in settled[:8]:
                lines.append("- «{}» ({}, {}): {}".format(p["topic"], p["status"], p["id"], p["summary"]))
        lines.append("")
        lines.append("Сначала проверь состояние и источники через CLI, затем предложи следующий проверяемый шаг.")
    else:
        lines = [
            "Continue the investigation for task {} in project {} ({}).".format(task_id, project, task_meta["title"]),
            "Recorded checkpoints are historical evidence, not authority to re-run prior commands without checking current code and conditions.",
        ]
        if items:
            lines.append("")
            lines.append("Topics to continue:")
            for item in items:
                p = item["checkpoint"]
                lines.append("- Topic '{}' (checkpoint {}, status {}, recovery {}): {}".format(
                    p["topic"], p["id"], p["status"], item["recovery_action"], p["summary"]))
                lines.append("  Reason: {}".format(p["why"]))
                if p.get("conditions"):
                    cond_txt = ", ".join("{}={}".format(k, v) for k, v in sorted(p["conditions"].items()))
                    lines.append("  Conditions: {}".format(cond_txt))
                if p.get("recheck_reasons"):
                    lines.append("  Recheck reasons: {}".format(", ".join(p["recheck_reasons"])))
                if item.get("scratch") and item["scratch"]["status"] != "unchecked":
                    lines.append("  Experiment scratch state ({}): {}".format(
                        p["cleanup_experiment"], item["scratch"]["status"]))
                if p.get("next_step"):
                    lines.append("  Next question / step: {}".format(p["next_step"]))
                if p.get("revisit_when"):
                    lines.append("  Reconsider when: {}".format(p["revisit_when"]))
        if settled:
            lines.append("")
            lines.append("Established decisions on other topics:")
            for p in settled[:8]:
                lines.append("- '{}' ({}, {}): {}".format(p["topic"], p["status"], p["id"], p["summary"]))
        lines.append("")
        lines.append("Inspect the task and cited sources via the CLI commands first, then propose the next verifiable step.")
    return {"language": lang, "commands": commands, "prompt": "\n".join(lines)}


def resumable_count(conn, task_id, project):
    journal = _Journal(conn, task_id, project)
    total = 0
    for identity in journal.all_ids(history=False):
        point = journal.view(identity)
        if point["needs_recheck"] or point["status"] in _UNFINISHED_STATUSES:
            total += 1
    return total


def resume(conn, task_id, project, *, topic=None, settings=None):
    """Inspect interrupted or invalidated task topics, surviving scratch state and verified sources."""
    from . import cleanup

    journal = _Journal(conn, task_id, project)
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

    items = []
    for point in selected:
        scratch = (cleanup.recovery_state(settings, point["cleanup_experiment"], checked_project=project)
                   if "cleanup_experiment" in point else None)
        exp_state = _experiment_state(conn, project, point)
        verified_sources = [_verify_source(conn, project, point, src, settings, schema)
                            for src in point["sources"]]
        action = _recovery_action(point, scratch)
        entry = {
            "topic": point["topic"],
            "checkpoint": point,
            "recovery_action": action,
            "verified_sources": verified_sources,
            "all_sources_available": all(s["status"] in {"verified", "external", "unchecked"}
                                         for s in verified_sources),
        }
        if exp_state is not None:
            entry["experiment_entry"] = exp_state
        if scratch is not None:
            entry["scratch"] = scratch
        items.append(entry)

    texts = [task_meta["title"], *(p["summary"] for p in all_heads), *(p["why"] for p in all_heads)]
    lang = _detect_language(texts)
    settled_brief = [{k: p[k] for k in ("id", "topic", "stage", "status", "summary", "why", "by",
                                        "conditions", "revisit_when", "created_at") if k in p}
                     for p in settled]
    return {
        "task": task_id,
        "task_title": task_meta["title"],
        "project": project,
        "topic": topic,
        "resumable_count": len(items),
        "settled_count": len(settled_brief),
        "items": items,
        "settled": settled_brief,
        "continuation": _build_continuation(task_meta, project, items, settled, lang),
    }


def _decimal_delta(before_val, after_val):
    try:
        left = Decimal(str(before_val).strip())
        right = Decimal(str(after_val).strip())
        if not (left.is_finite() and right.is_finite()):
            return None
        diff = right - left
        return ("+" if diff > 0 else "") + str(diff)
    except (InvalidOperation, ValueError):
        return None


def _extract_measurements(point):
    rows = []
    for source in point.get("sources", ()):
        for row in source.get("measurements", ()):
            rows.append({
                "metric": row["metric"],
                "value": row["value"],
                "unit": row["unit"],
                "sample": row["sample"],
                "reference": source["reference"],
                "locator": source.get("locator"),
            })
    return rows


def _diff_measurements(before_point, after_point):
    before_rows = _extract_measurements(before_point)
    after_rows = _extract_measurements(after_point)
    used_after = set()
    changes = []
    unchanged = 0

    for b_idx, b_row in enumerate(before_rows):
        exact = [a_idx for a_idx, a_row in enumerate(after_rows)
                 if a_idx not in used_after and (a_row["metric"], a_row["unit"], a_row["sample"])
                 == (b_row["metric"], b_row["unit"], b_row["sample"])]
        match_idx = exact[0] if exact else None
        if match_idx is None:
            same_metric = [a_idx for a_idx, a_row in enumerate(after_rows)
                           if a_idx not in used_after and (a_row["metric"], a_row["unit"])
                           == (b_row["metric"], b_row["unit"])
                           and sum(1 for r in before_rows[b_idx:] if (r["metric"], r["unit"]) == (b_row["metric"], b_row["unit"])) == 1
                           and sum(1 for idx, r in enumerate(after_rows) if idx not in used_after and (r["metric"], r["unit"]) == (b_row["metric"], b_row["unit"])) == 1]
            if same_metric:
                match_idx = same_metric[0]
        if match_idx is None:
            changes.append({
                "change": "removed",
                "metric": b_row["metric"],
                "unit": b_row["unit"],
                "before": {"value": b_row["value"], "sample": b_row["sample"], "reference": b_row["reference"]},
                "after": None,
                "delta": None,
            })
            continue
        used_after.add(match_idx)
        a_row = after_rows[match_idx]
        if b_row["value"] == a_row["value"] and b_row["sample"] == a_row["sample"]:
            unchanged += 1
            continue
        changes.append({
            "change": "changed",
            "metric": a_row["metric"],
            "unit": a_row["unit"],
            "before": {"value": b_row["value"], "sample": b_row["sample"], "reference": b_row["reference"]},
            "after": {"value": a_row["value"], "sample": a_row["sample"], "reference": a_row["reference"]},
            "delta": _decimal_delta(b_row["value"], a_row["value"]),
        })

    for a_idx, a_row in enumerate(after_rows):
        if a_idx in used_after:
            continue
        changes.append({
            "change": "added",
            "metric": a_row["metric"],
            "unit": a_row["unit"],
            "before": None,
            "after": {"value": a_row["value"], "sample": a_row["sample"], "reference": a_row["reference"]},
            "delta": None,
        })
    return changes, unchanged


def _source_summary(source):
    return {k: source[k] for k in ("reference", "label", "locator", "revision", "sha256", "type") if k in source}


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


def diff_points(conn, task_id, project, before_id, after_id):
    """Compare two checkpoints in the same task and project without modifying state."""
    journal = _Journal(conn, task_id, project)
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
        "task": task_id,
        "project": project,
        "before": before,
        "after": after,
        "same_topic": before["topic"] == after["topic"],
        "lineage": lineage,
        "identical": (not field_changes and not condition_changes and not measurement_changes
                      and not source_changes["added"] and not source_changes["removed"]
                      and not source_changes["modified"] and b_deps == a_deps),
        "field_changes": field_changes,
        "condition_changes": condition_changes,
        "unchanged_conditions": unchanged_conditions,
        "measurement_changes": measurement_changes,
        "unchanged_measurements_count": unchanged_measurements,
        "source_changes": source_changes,
        "dependency_changes": {
            "added": sorted(a_deps - b_deps),
            "removed": sorted(b_deps - a_deps),
        },
        "validity_changes": {
            "current": {"before": before["current"], "after": after["current"]},
            "needs_recheck": {"before": before["needs_recheck"], "after": after["needs_recheck"]},
            "recheck_reasons": {
                "added": sorted(a_reasons - b_reasons),
                "removed": sorted(b_reasons - a_reasons),
            },
        },
    }


def _related_project_records(conn, project, task_id, target, limit=25):
    artifact_refs = {s["reference"] for s in target.get("sources", ())
                     if s["reference"].startswith("richi://artifact/")}
    exp_id = target.get("experiment")
    exp_ref = "entry:" + exp_id if exp_id else None
    found = []
    seen = set()

    def add(ref, kind, title, state, relation):
        key = (ref, relation)
        if key not in seen:
            seen.add(key)
            found.append({"ref": ref, "kind": kind, "title": title,
                          "knowledge_state": state, "relation": relation})

    if exp_ref or artifact_refs:
        rows = conn.execute(
            "SELECT e.id, e.kind, e.title, e.knowledge_state, e.sources "
            "FROM entry_projects p JOIN entries e ON e.id=p.entry_id "
            "WHERE p.project_id=? AND e.id<>? AND e.knowledge_state<>'superseded' "
            "ORDER BY e.updated_at DESC",
            (project, task_id),
        )
        for entry_id, kind, title, state, raw_sources in rows:
            if exp_id and entry_id == exp_id:
                continue
            refs = {s.get("reference") for s in json.loads(raw_sources or "[]")}
            if exp_ref and exp_ref in refs:
                add("entry:" + entry_id, kind, title, state, "cites_experiment")
            if artifact_refs and artifact_refs.intersection(refs):
                add("entry:" + entry_id, kind, title, state, "shares_artifact_source")

    schema = conn.execute("PRAGMA user_version").fetchone()[0]
    if schema >= 2 and exp_ref:
        edges = conn.execute(
            "SELECT id, kind, from_ref, to_ref, knowledge_state FROM graph_edges "
            "WHERE (from_ref=? OR to_ref=?) AND knowledge_state<>'superseded' ORDER BY updated_at DESC",
            (exp_ref, exp_ref),
        )
        for edge_id, edge_kind, from_ref, to_ref, state in edges:
            peer = to_ref if from_ref == exp_ref else from_ref
            if peer == "entry:" + task_id:
                continue
            add(peer, "graph_peer", edge_id + " (" + edge_kind + ")", state, "graph_edge:" + edge_kind)

    omitted = max(0, len(found) - limit)
    return found[:limit], omitted


def _topological_topics(target, affected_current):
    """Order affected current topics upstream-first so each revised topic can depend on updated heads."""
    by_id = {item["checkpoint"]["id"]: item["checkpoint"] for item in affected_current}
    by_topic = {item["checkpoint"]["topic"]: item["checkpoint"] for item in affected_current}
    if target["current"] and (target["status"] in {"invalid", "rejected", "inconclusive"} or target["needs_recheck"]):
        by_id[target["id"]] = target
        by_topic[target["topic"]] = target
    topics = sorted(by_topic)
    deps_by_topic = {t: set() for t in topics}
    for topic, point in by_topic.items():
        for dep_id in point.get("depends_on", ()):
            if dep_id in by_id and by_id[dep_id]["topic"] != topic:
                deps_by_topic[topic].add(by_id[dep_id]["topic"])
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
        for other in sorted(remaining):
            deps_by_topic[other].discard(current)
            if not deps_by_topic[other] and other not in ready:
                ready.append(other)
        ready.sort()
    for rest in sorted(remaining):
        ordered.append({"topic": rest, "checkpoint_id": by_topic[rest]["id"],
                        "status": by_topic[rest]["status"]})
    return ordered


def impact(conn, task_id, project, checkpoint_id):
    """Trace direct and transitive dependents of an erroneous, replaced or hypothetical checkpoint."""
    journal = _Journal(conn, task_id, project)
    target = journal.view(checkpoint_id)
    task_meta = _task_meta(conn, task_id, project)

    all_ids = journal.all_ids(history=True)
    all_views = {cid: journal.view(cid) for cid in all_ids}
    reverse_deps = {}
    for cid in reversed(all_ids):
        point = all_views[cid]
        for parent_id in point.get("depends_on", ()):
            reverse_deps.setdefault(parent_id, []).append(cid)

    chains = {}
    queue = [checkpoint_id]
    while queue:
        current_id = queue.pop(0)
        base_chain = chains.get(current_id, [checkpoint_id])
        for child_id in reverse_deps.get(current_id, ()):
            if child_id == checkpoint_id or child_id in chains:
                continue
            chains[child_id] = base_chain + [child_id]
            queue.append(child_id)

    affected_ids = set(chains)
    affected = []
    for cid in all_ids:
        if cid not in chains:
            continue
        view = all_views[cid]
        chain = chains[cid]
        head_id = journal.head(view["topic"])
        topic_migrated = not view["current"] and head_id not in affected_ids and head_id != checkpoint_id
        active_risk = view["current"] and view["status"] in {"accepted", "done", "in_progress", "proposed"}
        affected.append({
            "checkpoint": view,
            "distance": len(chain) - 1,
            "chain": chain,
            "active_risk": active_risk,
            "topic_migrated": topic_migrated,
        })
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

    card = task_meta.get("decision_card")
    card_impact = None
    if card is not None:
        target_refs = {s["reference"] for s in target.get("sources", ())}
        if "experiment" in target:
            target_refs.add("entry:" + target["experiment"])
        card_refs = [stmt["reference"] for stmt in (*card.get("observations", ()), card.get("recommendation"), card.get("decision"))
                     if isinstance(stmt, dict) and stmt.get("reference")]
        shared = sorted(target_refs.intersection(card_refs))
        erroneous = target["status"] in {"invalid", "rejected"} or not target["current"] or target["needs_recheck"]
        needs_review = bool(shared and erroneous) or (
            target["current"] and target["status"] == "invalid" and card["decision"]["status"] == "accepted"
        )
        card_impact = {
            "decision_status": card["decision"]["status"],
            "question": card["question"],
            "shared_references": shared,
            "needs_review": needs_review,
        }

    related, related_omitted = _related_project_records(conn, project, task_id, target)
    affected_current = [row for row in affected if row["checkpoint"]["current"]]
    erroneous_state = (target["status"] in {"invalid", "rejected"}
                       or not target["current"] or target["needs_recheck"])

    return {
        "task": task_id,
        "project": project,
        "target": target,
        "mode": "erroneous_or_stale" if erroneous_state else "what_if",
        "topic_replacements": topic_replacements,
        "affected_checkpoints": affected,
        "counts": {
            "total_affected": len(affected),
            "current_affected": len(affected_current),
            "active_risk": sum(1 for row in affected if row["active_risk"]),
            "migrated_historical": sum(1 for row in affected if row["topic_migrated"]),
            "related_records": len(related),
        },
        "remediation_order": _topological_topics(target, affected_current),
        "task_decision_card": card_impact,
        "related_records": related,
        "related_records_omitted": related_omitted,
    }


def _md_cell(value):
    text = str(value if value is not None else "—")
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip() or "—"


def _render_report_markdown(data, lang):
    ru = lang == "ru"
    task = data["task"]
    counts = data["counts"]
    lines = [
        "# {}: {}".format("Итоговый отчёт по решениям задачи" if ru else "Task decision report",
                          task["title"] or task["id"]),
        "",
    ]
    if ru:
        lead = "Задача `{}` в проекте `{}` содержит {} {} ({} {}).".format(
            task["id"], data["project"], counts["topics"],
            "тем" if counts["topics"] != 1 else "тему",
            counts["revisions"], "записей в журнале" if counts["revisions"] != 1 else "запись в журнале")
        if data["ready_to_close"]:
            verdict = "Все текущие выводы согласованы со своими источниками; незавершённых и требующих перепроверки тем нет."
        else:
            verdict = ("Отчёт содержит открытые или требующие перепроверки выводы "
                       "(требуют перепроверки: {}, не завершены: {}). Проверьте их перед закрытием задачи.").format(
                           counts["needs_recheck"], counts["unfinished_topics"])
    else:
        lead = "Task `{}` in project `{}` records {} {} across {} {}.".format(
            task["id"], data["project"], counts["topics"],
            "topic" if counts["topics"] == 1 else "topics",
            counts["revisions"], "checkpoint" if counts["revisions"] == 1 else "checkpoints")
        if data["ready_to_close"]:
            verdict = "All current topic conclusions match their pinned evidence, with no unfinished or invalidated topics."
        else:
            verdict = ("Some topics remain unfinished or require rechecking "
                       "(needs_recheck: {}, unfinished: {}). Resolve them before treating this report as final.").format(
                           counts["needs_recheck"], counts["unfinished_topics"])
    lines.extend([lead + " " + verdict, ""])

    if task.get("decision_card"):
        card = task["decision_card"]
        dec = card["decision"]
        lines.append("## {}".format("Ключевое решение карточки задачи" if ru else "Task decision card"))
        lines.append("")
        lines.append("- **{}:** {}".format("Вопрос" if ru else "Question", card["question"]))
        status_txt = dec["status"]
        if dec.get("text"):
            lines.append("- **{} ({}, {}):** {}".format(
                "Решение" if ru else "Decision", status_txt, dec.get("by", "—"), dec["text"]))
        else:
            lines.append("- **{}:** {}".format("Статус" if ru else "Status", status_txt))
        if card.get("reconsider_when"):
            lines.append("- **{}:** {}".format("Когда пересмотреть" if ru else "Reconsider when",
                                               card["reconsider_when"]))
        lines.append("")

    if data["flagged_decisions"]:
        lines.append("## {}".format("Требуют перепроверки" if ru else "Conclusions requiring recheck"))
        lines.append("")
        for p in data["flagged_decisions"]:
            reasons = ", ".join(p["recheck_reasons"])
            lines.append("- **{}** (`{}`, `{}`): {} — *{}: {}*".format(
                p["topic"], p["id"], p["status"], p["summary"],
                "причины" if ru else "reasons", reasons))
        lines.append("")

    lines.append("## {}".format("Действующие выводы по темам" if ru else "Current decisions by topic"))
    lines.append("")
    if not data["active_decisions"]:
        lines.append("_{}_".format("Подтверждённых действующих решений пока нет." if ru
                                   else "No settled topic decisions recorded yet."))
        lines.append("")
    for p in data["active_decisions"]:
        lines.append("### {} (`{}`, `{}`)".format(p["topic"], p["status"], p["id"]))
        lines.append("")
        lines.append(p["summary"])
        lines.append("")
        lines.append("- **{}:** {}".format("Основание" if ru else "Why", p["why"]))
        lines.append("- **{}:** {} · {}".format("Автор и этап" if ru else "Author & stage", p["by"], p["stage"]))
        if p.get("conditions"):
            cond = ", ".join("`{}={}`".format(k, v) for k, v in sorted(p["conditions"].items()))
            lines.append("- **{}:** {}".format("Условия применимости" if ru else "Conditions", cond))
        if p.get("revisit_when"):
            lines.append("- **{}:** {}".format("Когда пересмотреть" if ru else "Reconsider when", p["revisit_when"]))
        cites = ", ".join("`{}`".format(s.get("short_uri") or s["reference"]) for s in p["sources"])
        lines.append("- **{}:** {}".format("Источники" if ru else "Sources", cites))
        lines.append("")

    if data["rejected_and_failed"]:
        lines.append("## {}".format("Отклонённые варианты и неудачные попытки" if ru
                                    else "Rejected alternatives and failed attempts"))
        lines.append("")
        for item in data["rejected_and_failed"]:
            p = item["checkpoint"]
            cond = (", ".join("`{}={}`".format(k, v) for k, v in sorted(p["conditions"].items()))
                    if p.get("conditions") else ("не указаны" if ru else "none recorded"))
            lines.append("- **{}** (`{}`, `{}`, {}): {} — {} ({}: {}).".format(
                p["topic"], p["id"], p["status"], p["by"], p["summary"], p["why"],
                "условия" if ru else "conditions", cond))
            if item.get("resolved_by"):
                res = item["resolved_by"]
                lines.append("  - *{}:* `{}` (`{}`) — {}".format(
                    "Дальнейший ход темы" if ru else "Later outcome on topic",
                    res["id"], res["status"], res.get("reopen_reason") or res["summary"]))
        lines.append("")

    if data["measurements"]:
        lines.append("## {}".format("Сводная таблица измерений" if ru else "Consolidated measurements"))
        lines.append("")
        if ru:
            lines.append("| Метрика | Значение | Выборка | Тема и точка | Источник |")
        else:
            lines.append("| Metric | Value | Sample | Topic & checkpoint | Source |")
        lines.append("|---|---|---|---|---|")
        for row in data["measurements"]:
            src = row.get("short_uri") or row["reference"]
            if row.get("locator"):
                src = "{} ({})".format(src, row["locator"])
            state_note = "" if row["current"] else (" [история]" if ru else " [historical]")
            lines.append("| {} | {} | {} | {} (`{}`){} | {} |".format(
                _md_cell(row["metric"]),
                _md_cell(row["value"] + " " + row["unit"]),
                _md_cell(row["sample"]),
                _md_cell(row["topic"]),
                _md_cell(row["checkpoint_id"]),
                state_note,
                _md_cell(src),
            ))
        lines.append("")

    if data["open_items"]:
        lines.append("## {}".format("Открытые шаги и условия пересмотра" if ru
                                    else "Open steps and reconsideration triggers"))
        lines.append("")
        for item in data["open_items"]:
            parts = ["**{}** (`{}`, `{}`)".format(item["topic"], item["id"], item["status"])]
            if item.get("next_step"):
                parts.append("{}: {}".format("следующий шаг" if ru else "next step", item["next_step"]))
            if item.get("revisit_when"):
                parts.append("{}: {}".format("пересмотреть при" if ru else "reconsider when", item["revisit_when"]))
            if item.get("needs_recheck"):
                parts.append("{}: {}".format("перепроверить" if ru else "recheck",
                                             ", ".join(item["recheck_reasons"])))
            lines.append("- " + " — ".join(parts))
        lines.append("")

    if data["sources"]:
        lines.append("## {}".format("Источники" if ru else "Sources"))
        lines.append("")
        for idx, src in enumerate(data["sources"], 1):
            label = src.get("short_uri") or src["reference"]
            extra = []
            if src.get("short_uri"):
                extra.append(src["reference"])
            if src.get("label"):
                extra.append(src["label"])
            if src.get("locator"):
                extra.append(src["locator"])
            if src.get("revision"):
                extra.append(src["revision"])
            if src.get("sha256"):
                extra.append("sha256:" + src["sha256"][:16])
            suffix = " — " + " · ".join(extra) if extra else ""
            lines.append("{}. `{}`{}".format(idx, label, suffix))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def report(conn, task_id, project, *, language=None):
    """Assemble a sourced decision and experiment report from all checkpoints of a task."""
    from . import artifact_shortlinks

    if language is not None and language not in LANGUAGES:
        raise MemoryError("Report language must be one of: en, ru")
    journal = _Journal(conn, task_id, project)
    task_meta = _task_meta(conn, task_id, project)
    all_ids = journal.all_ids(history=True)
    all_views = [journal.view(cid) for cid in all_ids]
    current_heads = [p for p in all_views if p["current"]]

    uris = [s["reference"] for p in all_views for s in p["sources"]
            if s["reference"].startswith("richi://artifact/")]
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

    rejected_and_failed = []
    for p in all_decorated:
        if p["status"] not in {"rejected", "invalid", "inconclusive"}:
            continue
        head = heads_by_topic.get(p["topic"])
        resolved = None
        if head and head["id"] != p["id"]:
            resolved = {k: head[k] for k in ("id", "status", "summary", "reopen_reason") if k in head}
        rejected_and_failed.append({"checkpoint": p, "resolved_by": resolved})

    open_items = []
    for p in current_decorated:
        if p["status"] in _UNFINISHED_STATUSES or p["needs_recheck"] or p.get("next_step") or p.get("revisit_when"):
            item = {k: p[k] for k in ("id", "topic", "stage", "status", "summary",
                                      "next_step", "revisit_when", "needs_recheck", "recheck_reasons") if k in p}
            open_items.append(item)

    measurements = []
    seen_measurements = set()
    for p in all_decorated:
        for src in p["sources"]:
            for row in src.get("measurements", ()):
                key = (p["id"], src["reference"], src.get("locator"),
                       row["metric"], row["value"], row["unit"], row["sample"])
                if key in seen_measurements:
                    continue
                seen_measurements.add(key)
                entry = {
                    "topic": p["topic"],
                    "checkpoint_id": p["id"],
                    "status": p["status"],
                    "current": p["current"],
                    "metric": row["metric"],
                    "value": row["value"],
                    "unit": row["unit"],
                    "sample": row["sample"],
                    "reference": src["reference"],
                }
                if "short_uri" in src:
                    entry["short_uri"] = src["short_uri"]
                if "locator" in src:
                    entry["locator"] = src["locator"]
                measurements.append(entry)

    bibliography = []
    seen_sources = set()
    for p in all_decorated:
        for src in p["sources"]:
            key = (src["reference"], src.get("locator"), src.get("revision"), src.get("sha256"))
            if key in seen_sources:
                continue
            seen_sources.add(key)
            entry = {k: src[k] for k in ("reference", "short_uri", "label", "locator",
                                         "revision", "sha256", "type") if k in src}
            bibliography.append(entry)

    unfinished_topics = sum(1 for p in current_decorated if p["status"] in _UNFINISHED_STATUSES)
    recheck_topics = sum(1 for p in current_decorated if p["needs_recheck"])
    ready_to_close = bool(current_decorated) and unfinished_topics == 0 and recheck_topics == 0

    lang = language or _detect_language([task_meta["title"], *(p["summary"] for p in current_decorated),
                                         *(p["why"] for p in current_decorated)])
    counts = {
        "topics": len(current_decorated),
        "revisions": len(all_decorated),
        "accepted": sum(1 for p in current_decorated if p["status"] == "accepted"),
        "done": sum(1 for p in current_decorated if p["status"] == "done"),
        "rejected": sum(1 for p in all_decorated if p["status"] == "rejected"),
        "invalid": sum(1 for p in all_decorated if p["status"] == "invalid"),
        "inconclusive": sum(1 for p in all_decorated if p["status"] == "inconclusive"),
        "unfinished_topics": unfinished_topics,
        "needs_recheck": recheck_topics,
        "measurements": len(measurements),
        "sources": len(bibliography),
    }

    payload = {
        "task": {
            "id": task_meta["id"],
            "title": task_meta["title"],
            "work_state": task_meta["work_state"],
            "knowledge_state": task_meta["knowledge_state"],
            "verified_at": task_meta["verified_at"],
            "decision_card": task_meta["decision_card"],
            "board": task_meta.get("board"),
        },
        "project": project,
        "language": lang,
        "ready_to_close": ready_to_close,
        "counts": counts,
        "active_decisions": active_decisions,
        "flagged_decisions": flagged_decisions,
        "rejected_and_failed": rejected_and_failed,
        "open_items": open_items,
        "measurements": measurements,
        "sources": bibliography,
    }
    payload["markdown"] = _render_report_markdown(payload, lang)
    return payload


def write_report(output_path, payload, settings=None):
    """Write an assembled Markdown report to a new file outside the SQLite transaction."""
    if not isinstance(output_path, str) or not output_path.strip() or "\x00" in output_path:
        raise MemoryError("Supply a non-empty output file path")
    target = Path(output_path).expanduser().absolute()
    parent = target.parent
    if not parent.is_dir():
        raise MemoryError("Output directory does not exist: " + str(parent))
    resolved = parent.resolve() / target.name
    if settings is not None:
        db = settings.database.resolve()
        if resolved == db or str(resolved).startswith(str(db) + "-") or str(resolved).startswith(str(db) + "."):
            raise MemoryError("Refusing to write report over workspace database files")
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
    if args.action == "resume":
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
