"""Keys and integrity checks for the per-project, per-task checkpoint journal."""

from datetime import datetime
import json

from . import artifact_objects, measurement_values
from .errors import ArtifactError, MemoryError


PREFIX = "checkpoint:v1:"
POINTS = PREFIX + "point:"
INDEX = PREFIX + "index:"
STATUSES = {"proposed", "accepted", "rejected", "in_progress", "done", "inconclusive", "invalid"}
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


def _validate_point(point, cid, store):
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
    deps = point.get("depends_on", [])
    if not isinstance(deps, list) or not all(map(_text, deps)) or len(set(deps)) != len(deps):
        raise ValueError("invalid dependencies")
    conditions = point.get("conditions", {})
    if not isinstance(conditions, dict) or not all(_text(k) and _text(v) for k, v in conditions.items()):
        raise ValueError("invalid conditions")
    evidence = set()
    if "experiment" in point:
        if not _text(point["experiment"]):
            raise ValueError("invalid experiment")
        evidence.add(point["experiment"])
    for src in point["sources"]:
        if not isinstance(src, dict) or not _text(src.get("reference")):
            raise ValueError("invalid source")
        if src["reference"].startswith("entry:"):
            evidence.add(src["reference"][6:])
        if src["reference"].startswith("richi://artifact/") or src.get("type") == "artifact":
            if src.get("type") != "artifact":
                raise ValueError("untyped artifact reference")
            artifact_objects.parse(src["reference"], store)
        if "measurements" in src:
            measurement_values.validate(src["measurements"])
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


def validate_store(conn):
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
            _validate_point(point, cid, store)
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
    except (ValueError, TypeError, RecursionError, ArtifactError) as exc:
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
