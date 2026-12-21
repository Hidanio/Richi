"""Keys and integrity checks for the per-project, per-task checkpoint journal."""

from datetime import datetime
import json
import re

from .. import artifact_objects, artifact_shortlinks
from ..errors import MemoryError


MAX_CHARS = 6000
PREFIX = "checkpoint:v1:"
POINTS = PREFIX + "point:"
INDEX = PREFIX + "index:"
STATUSES = {"proposed", "accepted", "rejected", "in_progress", "done", "inconclusive", "invalid"}
UNFINISHED_STATUSES = {"in_progress", "invalid", "inconclusive", "proposed"}
_DECODER = json.JSONDecoder()


def scope_key(project, task):
    return json.dumps([project, task], separators=(",", ":")) + ":"


def _text(value):
    return isinstance(value, str) and value.strip() and "\x00" not in value


def _split(key, prefix):
    # Both IDs can contain colons, quotes and even the literal sequence "]:current:".
    pair, end = _DECODER.raw_decode(key, len(prefix))
    if (not isinstance(pair, list) or len(pair) != 2 or not all(map(_text, pair))
            or key[len(prefix):end + 1] != scope_key(*pair) or not key[end + 1:]):
        raise ValueError("invalid scope")
    return tuple(pair), key[end + 1:]


def _rows(conn, prefix):
    return conn.execute("SELECT key, value FROM metadata WHERE key>=? AND key<? ORDER BY key",
                        (prefix, prefix[:-1] + ";"))


def current_rows(conn, project=None, *, gate="", patterns=()):
    """Read only live revisions, with an optional prefix index filter on the point rows."""
    prefix = INDEX if project is None else INDEX + "[" + json.dumps(project) + ","
    end = prefix[:-1] + (";" if project is None else "-")
    heads = conn.execute("SELECT key, value FROM metadata WHERE key>=? AND key<? AND instr(key, ']:current:')",
                         (prefix, end))
    pending = {}

    def fetch():
        marks = ",".join("?" for _ in pending)
        sql = "SELECT m.key, m.value FROM metadata m WHERE m.key IN (" + marks + ")" + gate
        for key, raw in conn.execute(sql, [*pending, *patterns]):
            yield (*pending[key], key, raw)

    for key, cid in heads:
        try:
            scope, tail = _split(key, INDEX)
        except (ValueError, RecursionError):
            continue
        if tail.startswith("current:") and _text(cid):
            pending[POINTS + scope_key(*scope) + cid] = scope
            if len(pending) == 400:
                yield from fetch()
                pending.clear()
    if pending:
        yield from fetch()


def current_points(conn, project=None, *, gate="", patterns=()):
    for pid, tid, key, raw in current_rows(conn, project, gate=gate, patterns=patterns):
        try:
            point = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            continue  # check reports malformed records separately
        if (isinstance(point, dict) and _text(point.get("id")) and _text(point.get("created_at"))
                and isinstance(point.get("sources"), list)
                and key == POINTS + scope_key(pid, tid) + point["id"]):
            yield pid, tid, point


def _validate_point(conn, project, point, cid, store, api):
    if (not isinstance(point, dict) or point.get("id") != cid
            or not all(_text(point.get(k)) for k in ("topic", "stage", "by", "summary", "why", "created_at", "task_updated_at"))
            or not _text(point.get("status")) or point["status"] not in STATUSES
            or "base" not in point or (point["base"] is not None and not _text(point["base"]))
            or ("branch_from" in point and not _text(point["branch_from"]))
            or not isinstance(point.get("sources"), list) or not point["sources"]
            or not isinstance(point.get("evidence_revisions"), dict)):
        raise ValueError("invalid checkpoint fields")
    if datetime.fromisoformat(point["created_at"].replace("Z", "+00:00")).tzinfo is None:
        raise ValueError("invalid checkpoint timestamp")
    for key in ("id", "topic", "stage", "by", "branch_from", "experiment"):
        if key in point:
            api.identifier(point[key], key)
    for key in ("next_step", "reopen_reason", "revisit_when"):
        if key in point:
            api.string(point[key], key)
    if "cleanup_experiment" in point:
        from .. import cleanup
        # A restore does not include live experiment receipts.
        cleanup.validate_experiment_id(point["cleanup_experiment"])
    generated = {"evidence_revisions", "created_at", "task_updated_at"}
    if len(api.dumps({k: v for k, v in point.items() if k not in generated})) > MAX_CHARS:
        raise ValueError("oversized checkpoint")
    if "confirmation" in point:
        confirmation = point["confirmation"]
        if not isinstance(confirmation, dict) or point["base"] is None:
            raise ValueError("invalid confirmation")
        if set(confirmation) - {"by", "reason", "review_token"} or not {"by", "reason"} <= set(confirmation):
            raise ValueError("invalid confirmation fields")
        if confirmation.get("by") is not None:
            api.identifier(confirmation["by"], "by")
        api.string(confirmation.get("reason"), "reason", nullable=True)
        token = confirmation.get("review_token")
        if token is not None and (not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token)):
            raise ValueError("invalid review token")
    deps = point.get("depends_on", [])
    if len(api.string_list(deps, "depends_on")) != len(deps):
        raise ValueError("invalid dependencies")
    conditions = point.get("conditions", {})
    if not isinstance(conditions, dict) or any(
        not _text(k) or "=" in k or any(ord(char) < 32 for char in k) or not _text(v)
        for k, v in conditions.items()
    ):
        raise ValueError("invalid conditions")
    evidence = set()
    if "experiment" in point:
        if not _text(point["experiment"]):
            raise ValueError("invalid experiment")
        evidence.add(point["experiment"])
    for src in api.sources(point["sources"]):
        if artifact_shortlinks.is_token(src["reference"]):
            raise ValueError("checkpoint must store the expanded artifact URI")
        if src["reference"].startswith("entry:"):
            evidence.add(src["reference"][6:])
        if src["reference"].startswith("richi://artifact/") or src.get("type") == "artifact":
            if src.get("type") != "artifact":
                raise ValueError("untyped artifact reference")
            entity, uid, path = artifact_objects.parse(src["reference"], store)
            # Versions, manifests and project memberships are append-only. A missing
            # target is corruption even when only a historical checkpoint cites it.
            row = conn.execute(
                """SELECT f.sha256 FROM artifact_versions v
                   JOIN artifact_projects p ON p.entity_id=v.entity_id AND p.project_id=?
                   LEFT JOIN artifact_files f ON f.entity_id=v.entity_id AND f.version_uid=v.version_uid AND f.path=?
                   WHERE v.entity_id=? AND v.version_uid=? AND v.closed=1""",
                (project, path, entity, uid),
            ).fetchone()
            if row is None or (path is not None and row[0] is None) or src.get("sha256") != row[0]:
                raise ValueError("invalid artifact citation for " + cid)
    pins = point["evidence_revisions"]
    if evidence != set(pins) or not all(map(_text, pins.values())):
        raise ValueError("invalid evidence revisions")


def _expected_index(conn, scope, points):
    if not conn.execute("SELECT 1 FROM entry_projects p JOIN entries e ON e.id=p.entry_id "
                        "WHERE p.project_id=? AND p.entry_id=? AND e.kind='task'", scope).fetchone():
        raise ValueError("missing task membership")
    # Replay append order once. Every historical base and dependency must have
    # been the head at that time, even if a newer revision has since replaced it.
    expected, heads, live = {}, {}, {}
    branches = {}
    prefix = INDEX + scope_key(*scope)
    for stamp, cid, topic, base, deps, anchor in sorted(points):
        if base != heads.get(topic) or any(dep not in live or dep == base for dep in deps):
            raise ValueError("broken base or dependency for " + cid)
        # A branch may start at any earlier revision, then stays on that anchor.
        if (anchor is not None and anchor not in branches) or (base is not None and branches[base] != anchor):
            raise ValueError("broken branch_from for " + cid)
        branches[cid] = anchor
        if prefix + "history:" + stamp in expected:
            raise ValueError("duplicate revision timestamp")
        expected[prefix + "history:" + stamp] = cid
        expected[prefix + "topic:" + json.dumps(topic) + ":" + stamp] = cid
        if base is not None:
            del live[base]
        live[cid] = stamp
        heads[topic] = cid
    for topic, cid in heads.items():
        expected[prefix + "head:" + topic] = cid
        expected[prefix + "current:" + live[cid]] = cid
    return expected


def _validate_confirmation(conn, scope, point):
    prefix = POINTS + scope_key(*scope)

    def read(identity):
        row = conn.execute("SELECT value FROM metadata WHERE key=?", (prefix + identity,)).fetchone()
        if not row:
            raise ValueError("missing confirmation input")
        return json.loads(row[0])

    base = read(point["base"])
    mutable = {"id", "base", "created_at", "task_updated_at", "confirmation",
               "evidence_revisions", "depends_on"}
    if any(point.get(k) != base.get(k) for k in (point.keys() | base.keys()) - mutable):
        raise ValueError("confirmation changes the decision")
    if ([read(d)["topic"] for d in point.get("depends_on", [])]
            != [read(d)["topic"] for d in base.get("depends_on", [])]):
        raise ValueError("confirmation changes dependency topics")


def validate_store(conn, api):
    """Check all journal keys without trusting the stored indexes or reading external sources."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone():
        return
    try:
        row = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()
        store = row[0] if row else None
        by_scope = {}
        for key, raw in _rows(conn, POINTS):
            scope, cid = _split(key, POINTS)
            if not isinstance(raw, str):
                raise ValueError("invalid point encoding")
            point = json.loads(raw)
            _validate_point(conn, scope[0], point, cid, store, api)
            if "confirmation" in point:
                _validate_confirmation(conn, scope, point)
            by_scope.setdefault(scope, []).append((point["created_at"], cid, point["topic"],
                                                   point["base"], point.get("depends_on", []), point.get("branch_from")))
        expected = {}
        for scope, points in by_scope.items():
            expected.update(_expected_index(conn, scope, points))
        for key, value in _rows(conn, PREFIX):
            if not key.startswith(POINTS) and (key not in expected or expected.pop(key) != value):
                raise ValueError("unexpected index entry " + key)
        if expected:
            raise ValueError("missing index entry " + next(iter(expected)))
    except (ValueError, TypeError, RecursionError, MemoryError, KeyError, AttributeError) as exc:
        raise MemoryError("Corrupt checkpoint metadata: " + str(exc)) from exc


def stats(conn):
    """Count decision journals separately from tables and rebuildable indexes."""
    revisions = conn.execute("SELECT count(*) FROM metadata WHERE key>=? AND key<?",
                             (POINTS, POINTS[:-1] + ";")).fetchone()[0]
    tasks = set()
    topics = in_progress = 0
    for project, task, point in current_points(conn):
        tasks.add((project, task))
        topics += 1
        in_progress += point.get("status") == "in_progress"
    return {"journals": len(tasks), "topics": topics, "revisions": revisions, "in_progress": in_progress}
