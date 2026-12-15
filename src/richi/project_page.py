"""Project overview and scoped knowledge projections for the local map."""

from contextlib import closing
import hashlib
import heapq
from itertools import islice
import json
import re
import shlex
import sqlite3
from urllib.parse import parse_qs

from . import artifact_catalog, artifact_shortlinks, compact, graph, map_access, measurements, memory, recall, scenario_tasks, tool_catalog, tracker


CATEGORIES = ("materials", "concepts", "tools")
KINDS = memory.KINDS | {"concept", "tool"}
# Both lists and counts use the same membership rules. A tool can belong to a
# project through documented use in a confirmed entry as well as direct use.
_CATALOG = """
    SELECT 'materials' AS category, 'entry:' || e.id AS ref, e.title, e.summary,
           e.kind, e.knowledge_state, e.updated_at, e.work_state, e.tags
    FROM entry_projects p JOIN entries e ON e.id = p.entry_id
    WHERE p.project_id = :project
      AND NOT (e.kind = 'task' AND (CASE WHEN json_valid(e.tags) THEN EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value = 'scenario-run') ELSE 0 END))
    UNION ALL
    SELECT CASE e.kind WHEN 'concept' THEN 'concepts' ELSE 'tools' END,
           'entity:' || e.id, e.title, e.summary, e.kind, e.knowledge_state, e.updated_at, NULL, '[]'
    FROM entities e WHERE
        (e.kind = 'concept' AND EXISTS (
            SELECT 1 FROM graph_edges g WHERE g.from_ref = 'entity:' || e.id
            AND g.to_ref = 'project:' || :project AND g.kind = 'used_in'
            AND g.knowledge_state = 'confirmed' AND json_array_length(g.sources) > 0))
        OR (e.kind = 'tool' AND :project IN (""" + tool_catalog.project_scope_sql("'entity:' || e.id") + """))
"""


annotate_artifact_sources = artifact_shortlinks.annotate_sources


def _reading_preview(text):
    """Keep one continuous passage, preferring complete sentences at the length limit."""
    text = (text or "").strip()
    authored = compact.authored_lead(text)
    lead = authored or text
    if compact.has_run_history(text) or compact.has_omission(lead):
        return ""
    if authored:
        return lead if len(lead) <= 900 and len(lead.splitlines()) <= 10 else ""
    window = "".join(lead[:700].splitlines(keepends=True)[:8])
    if window == lead:
        return lead
    paragraphs = list(re.finditer(r"\r?\n[ \t]*\r?\n", window))
    start = paragraphs[-1].end() if paragraphs else 0
    hard = "".join(lead[:900].splitlines(keepends=True)[:10])
    next_break = re.search(r"\r?\n[ \t]*\r?\n", lead[start:])
    paragraph_end = start + next_break.start() if next_break else len(lead)
    sample = lead[start:min(len(hard), paragraph_end)]
    quantities = list(re.finditer(r"(?<![\w-])\d+(?:[.,]\d+)?", sample))
    sentence_stop = r'''(?:[.!?][»”"')\]]*(?=\s)|\n)'''
    if len(quantities) >= 2:
        if paragraph_end <= len(hard):
            return lead[:paragraph_end].rstrip()
        # A pair of figures and the following sentence often describe different
        # populations. Keep the adjacent sentence intact when it fits.
        pair_end = start + quantities[1].end()
        ends = [stop.end() for stop in re.finditer(sentence_stop, lead[:len(hard) + 1])
                if pair_end <= stop.end() <= len(hard)]
        if len(ends) >= 2:
            end = max(ends[1], max((p for p in ends if p <= len(window)), default=0))
            return lead[:end].rstrip()
    if paragraphs:
        return lead[:paragraphs[-1].start()].rstrip()
    # Inspect the following character in the original so a decimal or a word
    # at the character limit cannot look like the end of a sentence.
    stops = re.finditer(sentence_stop, lead[:len(window) + 1])
    end = max((stop.end() for stop in stops if stop.end() <= len(window)), default=0)
    if end:
        return window[:end].rstrip()
    # One long sentence or identifier may contain no natural sentence boundary.
    words = window.rsplit(None, 1)
    return words[0] if len(words) == 2 and not lead[len(window)].isspace() else window.rstrip()


_CAVEAT_LABEL = re.compile(
    r"(?im)^[ \t]{0,3}(?:#{1,6}[ \t]+)?(?:\*\*)?"
    r"(?:ограничени[ея]|оговорк[аи]|limitations?|caveats?)"
    r"(?:\*\*)?(?:[ \t]*:(?:\*\*)?[ \t]*|[ \t]*(?=\r?$))")
_MARKDOWN_HEADING = re.compile(r"[ \t]{0,3}(#{1,6})[ \t]")
_SOURCES_LABEL = re.compile(r"[ \t]{0,3}(?:источники|sources):[ \t]", re.I)
_CODE_FENCE = re.compile(r"[ \t]{0,3}(`{3,}|~{3,})")


def _caveat_sections(text):
    """Scan once, ignoring headings inside fenced examples and keeping disjoint bodies."""
    fence = ""
    section = None
    offset = 0
    for line in text.splitlines(keepends=True):
        start = offset
        offset += len(line)
        marker = _CODE_FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = ""
            continue
        if marker and (marker[1][0] == "~" or "`" not in line[marker.end():]):
            fence = marker[1]
        heading = _MARKDOWN_HEADING.match(line)
        level = len(heading[1]) if heading else 0
        label = _CAVEAT_LABEL.match(line)
        if section is not None:
            # Keep paragraphs, subheadings and labels like "Production: ..."
            # together until the next section of the same or higher level.
            if section_level:
                if not level or level > section_level:
                    continue
            if level or label or _SOURCES_LABEL.match(line) or (has_body and line.isspace()):
                yield section, text[body_start:start].strip()
                section = None
            elif not line.isspace():
                has_body = True
        if label:
            section = start
            section_level = level
            body_start = start + label.end()
            has_body = bool(line[label.end():].strip())
    if section is not None:
        yield section, text[body_start:].strip()


def _set_preview(payload, text, key="preview"):
    """Keep an explicitly labelled qualification beside its result when the lead omits it."""
    if text and (len(text) > 700 or len(text.splitlines()) > 8):
        payload["long_text"] = True
    lead = _reading_preview(text)
    payload[key] = lead
    payload.pop("preview_caveat", None)
    payload.pop("preview_incomplete", None)
    if lead == text or not text:
        return
    if not lead and text.strip():
        payload["preview_incomplete"] = True
        return
    missing = []
    lead_start = text.find(lead)
    for start, body in _caveat_sections(text):
        position = start - lead_start
        # A substring may have the opposite meaning ("failures" / "no
        # failures"). Only skip a repeated lead or an already visible section.
        if body and (body == lead or (0 <= position < len(lead) and body in lead[position:])):
            continue
        missing.append(body)
        if 0 <= position < len(lead):
            payload[key] = lead[:position].rstrip()
            lead = payload[key]
        if len(missing) > 1:
            break
    if missing:
        # Multiple contexts, lengthy qualifications and already excerpted evidence
        # require reading the source section in the full card.
        body = missing[0]
        payload["preview_caveat"] = (body if len(missing) == 1 and len(body) <= 550
                                     and len(body.splitlines()) <= 5 and not compact.has_omission(body)
                                     else "")


def _list_measurements(conn, items, project):
    """Load citations only for visible cards that have stored measurements."""
    rows = {item.get("ref") or "entry:" + item["id"]: item for item in items}
    for family, table in (("entry", "entries"), ("entity", "entities")):
        ids = [ref.partition(":")[2] for ref in rows if ref.startswith(family + ":")]
        if not ids:
            continue
        sql = ("SELECT id, updated_at, sources FROM " + table + " t WHERE id IN ("
               + ",".join("?" for _ in ids) + ") AND (" + measurements.INLINE_PREDICATE
               + " OR EXISTS (SELECT 1 FROM metadata WHERE key = ? || t.id))")
        for identity, updated, raw in conn.execute(sql, (*ids, measurements.KEY_PREFIX + family + ":")):
            sources = json.loads(raw)
            measurements.restore(conn, family, dict(id=identity, updated_at=updated, sources=sources), counts_only=True)
            measurements.preview_rows(conn, family, identity, sources)
            selected = [{k: s[k] for k in ("reference", "label", "locator", "sha256", "measurement_preview") if k in s}
                        for s in sources if s.get("measurement_preview")]
            if selected:
                annotate_artifact_sources(conn, selected, project, conn.execute("PRAGMA user_version").fetchone()[0])
                rows[family + ":" + identity]["measurement_sources"] = selected


def read(conn, project, view="overview", category="all", kind="", hypothesis="0",
         query="", limit=25, offset=0):
    project = memory.identifier(project, "project")
    if graph.node_state(conn, "project:" + project) is None:
        raise memory.NotFoundError("Unknown project: " + project)
    meta = graph.node(conn, "project:" + project, memory)
    tracker._check_page(limit, offset)
    if (view not in {"overview", "knowledge"} or category not in ("all", *CATEGORIES)
            or kind and kind not in KINDS or hypothesis not in ("0", "1") or len(query) > 500):
        raise memory.MemoryError("Invalid project catalog filter")
    params = {"project": project, "limit": limit + 1, "offset": offset}
    filters = ["knowledge_state <> 'superseded'"]
    if hypothesis == "1":
        filters.append("knowledge_state = 'hypothesis'")
    for key, value in (("category", category if category != "all" else ""), ("kind", kind)):
        if value:
            filters.append(key + " = :" + key)
            params[key] = value
    if query:
        from . import checkpoints
        conn.create_function("project_fold", 1, str.casefold)
        hits = checkpoints.matching_tasks(conn, project, query.casefold())
        conn.create_function("project_cp_match", 1, lambda ref: ref.startswith("entry:") and (project, ref[6:]) in hits)
        filters.append("(instr(project_fold(title || ' ' || summary || ' ' || ref), :needle) > 0 "
                       "OR project_cp_match(ref))")
        params["needle"] = query.casefold()
    source = " FROM (" + _CATALOG + ") WHERE " + " AND ".join(filters)
    counts = dict.fromkeys(CATEGORIES, 0)
    counts.update(dict(conn.execute("SELECT category, count(*)" + source + " GROUP BY category", params)))
    rows = conn.execute("SELECT ref, title, kind, knowledge_state, work_state, summary, tags"
                        + source + " ORDER BY updated_at DESC, ref LIMIT :limit OFFSET :offset", params)
    result = dict(tracker._page([dict(row) for row in rows], limit, offset), project_card=meta, counts=counts)
    for row in result["items"]:
        tags = row.pop("tags")
        research = _legacy_research_result(dict(row, tags=json.loads(tags))) if row["kind"] == "experiment" else None
        _set_preview(row, research["observations"] if research else row["summary"])
        row["summary"] = row["summary"][:240]
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if view == "knowledge":
        _list_measurements(conn, result["items"], project)
    annotate_artifact_sources(conn, meta["sources"], project, version)
    visible_tasks = {row["ref"][6:]: row for row in result["items"] if row["kind"] == "task"}
    if version >= 5 and visible_tasks:
        marks = ",".join("?" for _ in visible_tasks)
        for task_id, stage, outcome in conn.execute(
                "SELECT task_id, stage, result FROM tracker_board WHERE task_id IN (" + marks + ")", tuple(visible_tasks)):
            visible_tasks[task_id]["board_stage"] = stage
            if outcome:
                _set_preview(visible_tasks[task_id], outcome)
    if view == "overview":
        if version >= 6:
            filters = dict(project=project, task=None, role=None, id=None, kind=None, all=False)
            sql, params = artifact_catalog.count_sql(filters)
            result["artifact_count"] = conn.execute(sql, params).fetchone()[0]
        if version >= 4 and not graph.is_artifact_draft(conn):
            tracker._require_schema(conn, board=version >= 5)
            board_join = "LEFT JOIN tracker_board b ON b.task_id = i.entry_id" if version >= 5 else ""
            waiting = "(b.task_id IS NULL AND (e.work_state IS NULL OR e.work_state='planned')) OR b.stage='planned'" if version >= 5 else "e.work_state IS NULL OR e.work_state='planned'"
            board_count = "count(b.task_id)" if version >= 5 else "NULL"
            row = conn.execute("""
                SELECT count(CASE WHEN i.role='todo' AND i.state='open' THEN 1 END) AS todos,
                       count(CASE WHEN i.role='task' AND (""" + waiting + """) THEN 1 END) AS backlog,
                       """ + board_count + """ AS board
                FROM tracker_items i JOIN entries e ON e.id=i.entry_id """ + board_join + """
                WHERE i.project_id=?
                  AND NOT (e.kind='task' AND (CASE WHEN json_valid(e.tags) THEN EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value='scenario-run') ELSE 0 END))""", (project,)).fetchone()
            result["work"] = dict(row)
    return result


def annotate(conn, items, project=None):
    """Decorate one bounded web page of tracker rows without exposing claim receipts."""
    if not items:
        return
    for item in items:
        if "summary" in item:
            _set_preview(item, item.get("result") or item["summary"])
    _list_measurements(conn, [item for item in items if "summary" in item], project)
    refs = ["entry:" + item["id"] for item in items if item["role"] == "task"]
    if refs:
        marks = ",".join("?" for _ in refs)
        sql = "SELECT source_ref, count(*) FROM tracker_items WHERE role='todo' AND source_ref IN (" + marks + ")"
        if project is not None:
            sql += " AND project_id=?"
            refs.append(project)
        counts = dict(conn.execute(sql + " GROUP BY source_ref", refs))
        for item in items:
            item["thought_count"] = counts.get("entry:" + item["id"], 0)
    sources = {r["source_ref"][6:] for r in items if (r.get("source_ref") or "").startswith("entry:")}
    if sources:
        marks = ",".join("?" for _ in sources)
        board = conn.execute("PRAGMA user_version").fetchone()[0] >= 5
        fields = "b.stage, b.owner" if board else "NULL AS stage, NULL AS owner"
        join = "LEFT JOIN tracker_board b ON b.task_id=e.id" if board else ""
        rows = conn.execute(
            "SELECT e.id, e.title, e.kind, e.work_state, " + fields +
            ", EXISTS (SELECT 1 FROM entry_projects ep WHERE ep.entry_id=e.id AND ep.project_id=?) AS in_project "
            "FROM entries e " + join + " WHERE e.id IN (" + marks + ")", (project, *sources))
        lookup = {row["id"]: row for row in rows}
        for item in items:
            ref = item.get("source_ref") or ""
            source = lookup.get(ref[6:]) if ref.startswith("entry:") else None
            if source:
                item.update(source_title=source["title"], source_kind=source["kind"],
                            source_stage=source["stage"] or source["work_state"],
                            source_owner=source["owner"], source_in_project=bool(source["in_project"]))


def _legacy_research_result(record):
    """Project the four labelled fields written by the original engineering-research template."""
    if record["kind"] != "experiment" or "scenario:engineering-research" not in (record.get("tags") or []):
        return None
    text = record.get("summary") or ""
    if not text.startswith("Hypotheses & criteria: ") or "\n--- Run " in text:
        return None
    for label in ("\nMeasurements: ", "\nVerified observations & trade-offs: "):
        if text.count(label) != 1:
            return None
        text = text.partition(label)[2]
    if text.count("\nOutcome (") != 1:
        return None
    observations, _, outcome = text.partition("\nOutcome (")
    choice, separator, comment = outcome.partition("): ")
    if separator and choice in {"adopt_recommendation", "record_experiment_only", "save_followup_hypothesis"}:
        return {"choice": choice, "comment": comment, "observations": observations}
    return None


def _checkpoint_count(journal, topic=None, after=""):
    """Count revisions using just the ordered timestamp keys, optionally after a known revision."""
    prefix = journal.stream(topic)
    return journal.conn.execute("SELECT count(*) FROM metadata WHERE key>? AND key<?",
                                (prefix + after, prefix[:-1] + ";")).fetchone()[0]


def _checkpoint_preview(point):
    text = point["summary"]
    return dict(id=point["id"], topic=point["topic"], status=point["status"],
                summary=text if len(text) <= 180 else text[:179].rstrip() + "…")


def _checkpoint_summary(journal):
    journal.preload()
    heads = [journal.view(cid) for cid in journal.all_ids(history=False)]
    active = [p for p in heads if p["status"] == "in_progress"]
    latest = (active or heads)[0] if heads else None
    return dict(project=journal.project, summary=True, total=_checkpoint_count(journal),
                branch_count=sum("branch_from" in p for p in heads), active_count=len(active),
                attention_count=sum(p["needs_recheck"] for p in heads),
                latest=dict(_checkpoint_preview(latest), stage=latest["stage"]) if latest else None)


def _checkpoint_diagram(journal, offset):
    """Read oldest first so appending a revision cannot shift the next page."""
    limit = 250
    prefix = journal.stream(None)
    total = _checkpoint_count(journal)
    journal.load_heads()
    rows = journal.conn.execute("""
        SELECT value FROM metadata WHERE key >= ? AND key < ?
        ORDER BY key LIMIT ? OFFSET ?
    """, (prefix, prefix[:-1] + ";", limit, offset))
    items = []
    for number, (identity,) in enumerate(rows, offset + 1):
        point = journal.view(identity)
        item = _checkpoint_preview(point)
        item.update(number=number, stage=point["stage"], current=point["current"],
                    needs_recheck=point["needs_recheck"])
        if "branch_from" in point:
            item["branch_from"] = point["branch_from"]
        items.append(item)
    return dict(diagram=True, project=journal.project, total=total, items=items,
                next_offset=offset + limit if offset + limit < total else None)


def _checkpoint_window(journal, topics, offset, limit):
    """Merge main topics by timestamp without materializing the history of any lane."""
    if len(topics) == 1:
        return journal.ids(True, topics[0], limit, offset)

    def stamps(topic):
        prefix = journal.stream(topic)
        for key, cid in journal.conn.execute(
            "SELECT key, value FROM metadata WHERE key>=? AND key<? ORDER BY key DESC",
            (prefix, prefix[:-1] + ";"),
        ):
            yield key[len(prefix):], cid

    merged = heapq.merge(*(stamps(topic) for topic in topics), reverse=True)
    return [cid for _, cid in islice(merged, offset, offset + limit)]


def _checkpoint_branches(journal, heads, child_counts):
    """A later revision changes the branch preview, but not the order of its siblings."""
    branches = []
    for head in heads:
        prefix = journal.stream(head["topic"])
        count, first = journal.conn.execute(
            "SELECT count(*), min(key) FROM metadata WHERE key>=? AND key<?",
            (prefix, prefix[:-1] + ";"),
        ).fetchone()
        preview = _checkpoint_preview(head)
        preview.update(count=count, child_count=child_counts.get(head["topic"], 0),
                       needs_recheck=journal.view(head["id"])["needs_recheck"])
        branches.append((first[len(prefix):], preview))
    return [preview for _, preview in sorted(branches)]


def _checkpoint_tree(journal, offset, limit, selected, lane_id):
    """A lane contains either all main topics or one side topic, including prior revisions."""
    journal.preload()
    heads = [journal.get(journal.head(topic)) for topic in journal.topics()]
    branches = {}
    for head in heads:
        if "branch_from" in head:
            branches.setdefault(head["branch_from"], []).append(head)
    child_counts = {}
    for parent, children in branches.items():
        topic = journal.get(parent)["topic"]
        child_counts[topic] = child_counts.get(topic, 0) + len(children)
    target = journal.get(selected or lane_id) if selected or lane_id else None
    revisions = _checkpoint_count(journal)

    def number(cid):
        return revisions - _checkpoint_count(journal, after=journal.get(cid)["created_at"])

    lane = None
    if target and "branch_from" in target:
        topics = [target["topic"]]
        latest_id = journal.head(target["topic"])
        origin = target["branch_from"]
        lane = dict(id=latest_id, topic=target["topic"], origin_id=origin, origin_number=number(origin))
    else:
        main = [head for head in heads if "branch_from" not in head]
        latest = max(main, key=lambda p: p["created_at"], default=None)
        latest_id = latest["id"] if latest else None
        # The global history index is already the main lane until a side topic is created.
        topics = [head["topic"] for head in main] if branches else [None]
    total = sum(_checkpoint_count(journal, topic) for topic in topics) if branches else revisions
    if selected:
        newer = sum(_checkpoint_count(journal, topic, target["created_at"]) for topic in topics)
        offset = newer // limit * limit
    items = []
    for cid in reversed(_checkpoint_window(journal, topics, offset, limit)):
        point = journal.view(cid)
        point.update(number=number(cid), branches=_checkpoint_branches(journal, branches.get(cid, ()), child_counts))
        items.append(point)
    more = offset + limit < total
    # A previous revision may cite evidence no head uses anymore. The latest
    # entry history ID catches edits and additions, the count catches removals.
    # Both lookups use project membership and history indexes, not journal bodies.
    evidence = None
    if revisions > len(heads):
        evidence = tuple(journal.conn.execute("""
            SELECT count(*), max((SELECT h.id FROM entry_history h
                                  WHERE h.entry_id=p.entry_id ORDER BY h.id DESC LIMIT 1))
            FROM entry_projects p WHERE p.project_id=?
        """, (journal.project,)).fetchone())
    stale = [head["id"] for head in heads if journal.view(head["id"])["needs_recheck"]]
    validity = hashlib.sha256(memory.dumps([stale, evidence]).encode()).hexdigest()
    return dict(tree=True, project=journal.project, task=journal.task_id, lane=lane,
                diagram_validity=validity,
                latest_id=latest_id, items=items, total=total, offset=offset, revision_count=revisions,
                branch_count=sum(map(len, branches.values())), has_more=more,
                next_offset=offset + limit if more else None)


def _checkpoint_page(conn, record, params, *, schema=0):
    """Keep decisions separate from the board shared by a task's projects."""
    from . import checkpoints

    mode = params.get("checkpoints", "current")
    history = mode == "history"
    topic = params.get("checkpoint_topic")
    for name in ("checkpoint_topic", "checkpoint_lane", "checkpoint_before", "checkpoint_after",
                 "checkpoint_impact", "checkpoint_resume_topic", "checkpoint_pick"):
        if params.get(name) is not None:
            memory.identifier(params[name], name)
    scope = params.get("project")
    task_id = record["native_id"]
    if scope is None:
        if len(record["project_ids"]) != 1:
            if not any(checkpoints.has_any(conn, task_id, pid) for pid in record["project_ids"]):
                return None
            if mode in {"summary", "diagram"}:
                return {"project": None, mode: True}
            chooser = {"project": None, "history": history, "topic": topic}
            if mode == "tree":
                chooser["tree"] = True
            return chooser
        scope = record["project_ids"][0]
    offset = params.get("checkpoint_offset", 0)
    limit = 5
    journal = checkpoints.open_journal(conn, task_id, scope)
    if mode == "summary":
        return _checkpoint_summary(journal)
    if mode == "diagram":
        return _checkpoint_diagram(journal, offset)
    if mode == "tree":
        limit = 20
        selected = params.get("checkpoint_impact") or params.get("checkpoint_pick")
        page = _checkpoint_tree(journal, offset, limit, selected, params.get("checkpoint_lane"))
        offset = page["offset"]
    else:
        page = checkpoints.list_points(conn, task_id, scope, history=history, topic=topic,
                                       limit=limit, offset=offset, journal=journal)
    for point in page["items"]:
        annotate_artifact_sources(conn, point["sources"], scope, schema)
    result = dict(page, history=history, topic=topic,
                  resumable_count=checkpoints.resumable_count(conn, task_id, scope, journal=journal),
                  previous_offset=max(0, offset - limit) if offset else None)
    if params.get("checkpoint_resume") == "1":
        result["_pending_resume"] = checkpoints.prepare_resume(
            conn, task_id, scope, topic=params.get("checkpoint_resume_topic"), journal=journal
        )
    if "checkpoint_before" in params:
        result["diff"] = checkpoints.diff_points(
            conn, task_id, scope, params["checkpoint_before"], params["checkpoint_after"], journal=journal
        )
    if "checkpoint_impact" in params:
        result["impact"] = checkpoints.impact(
            conn, task_id, scope, params["checkpoint_impact"], journal=journal
        )
    if params.get("checkpoint_report") == "1":
        report = checkpoints.report(conn, task_id, scope, journal=journal, web=True)
        # Slugs can collide. Bind publication to the exact project, task and report revision.
        identity = hashlib.sha256(memory.dumps([scope, task_id]).encode())
        report["publication_scope"] = identity.hexdigest()[:16]
        markdown = report["markdown"].encode()
        report["markdown_sha256"] = hashlib.sha256(markdown).hexdigest()
        identity.update(markdown)
        report["publication_revision"] = identity.hexdigest()[:24]
        result["report"] = report
    return result


def _change_task_rules(conn, workspace, action, params):
    field = "text" if action == "task-rule-add" else "review_token"
    memory.fields(params, {"project", "task_id", "revision", "expected_version", field})
    return tracker.board_rules(
        conn, workspace, params.get("project"), params.get("task_id"), "human:local",
        "task-add" if field == "text" else "task-delete",
        revision=params.get("revision"), expected_version=params.get("expected_version"),
        **{field: params.get(field)})


def handle_tracker_http(database, store, workspace, settings, *, query=None, body=None, card=False,
                        board=False, project_page=False, edit_key=None, require_edit_key=None):
    """Execute a loopback `/api/tracker*` or `/api/project` request and return `(status, payload)` or `None`."""
    if not store:
        store = ("--workspace", "default", "--db", str(database))
    reading = query is not None
    board_stages = ("planned", "in_progress", "done")
    if reading:
        try:
            allowed = {"project", "view", "query", "limit", "offset", "task_id", "source_ref"}
            if card:
                allowed = {
                    "ref", "project", "thought", "full",
                    "checkpoints", "checkpoint_offset", "checkpoint_topic", "checkpoint_lane",
                    "checkpoint_before", "checkpoint_after", "checkpoint_impact",
                    "checkpoint_resume", "checkpoint_resume_topic", "checkpoint_report",
                    "checkpoint_pick",
                }
            if project_page:
                allowed = {"project", "view", "query", "limit", "offset", "category", "kind", "hypothesis"}
            if board:
                allowed = {"project", "query", "limit", *(stage + "_offset" for stage in board_stages)}
            fields = parse_qs(query, keep_blank_values=True, strict_parsing=True,
                              max_num_fields=len(allowed)) if query else {}
            if (card and "ref" not in fields) or (project_page and "project" not in fields) or fields.keys() - allowed or any(
                    len(values) != 1 for values in fields.values()):
                raise ValueError
            params = {key: values[0] for key, values in fields.items()}
            mode = params.get("checkpoints", "current")
            if card and (params.get("full", "0") not in {"0", "1"}
                         or mode not in {"current", "history", "tree", "summary", "diagram"}
                         or (mode == "diagram" and params.keys() - {"ref", "project", "checkpoints", "checkpoint_offset"})
                         or (mode == "summary" and any(name.startswith("checkpoint_") for name in params))
                         or ("checkpoint_lane" in params and mode != "tree")
                         or ("checkpoint_topic" in params and mode != "history")
                         or ("checkpoint_before" in params) != ("checkpoint_after" in params)
                         or params.get("checkpoint_resume", "0") not in {"0", "1"}
                         or ("checkpoint_resume_topic" in params and params.get("checkpoint_resume") != "1")
                         or params.get("checkpoint_report", "0") not in {"0", "1"}
                         or not re.fullmatch(r"[0-9]{1,15}", params.get("checkpoint_offset", "0"))):
                raise ValueError
            for key in params:
                if key in {"limit", "offset"} or key.endswith("_offset"):
                    params[key] = int(params[key])
        except ValueError:
            return 400, {"error": "Invalid tracker list parameters", "code": "invalid_request"}
        editing = edit_key()
        if editing is None:
            return None
    else:
        if not require_edit_key():
            return None
        if not isinstance(body, dict) or not isinstance(body.get("action"), str):
            return 400, {"error": "Expected a tracker command", "code": "invalid_request"}
        params = dict(body)
        action = params.pop("action")
        if "actor" in params:
            return 400, {"error": "The map supplies the current actor", "code": "invalid_request"}
        if action in {"claim", "release", "finish", "requeue"}:
            params["actor"] = "human:local"
    try:
        experiment = params.pop("experiment", None) if not reading and action == "finish" else None
        task_files = review_error = None
        if experiment is not None:
            from . import sanitizer_tasks
            if settings is None or not isinstance(experiment, str) or not re.fullmatch(r"[a-f0-9]{32}", experiment):
                return 400, {"error": "Invalid experiment ID", "code": "invalid_request"}
            _, task_files, review_error = sanitizer_tasks.finish_review(
                settings, experiment, params.get("project"), timeout=8)
        with closing(memory.connect_workspace(database, readonly=reading)) as conn, memory.transaction(conn, write=not reading):
            memory.backend(conn)
            if reading:
                if (project_page or card) and conn.execute("PRAGMA user_version").fetchone()[0] < 2:
                    raise tracker.MigrationRequired("Project and node pages require a store with graph support")
                store_id = map_access.store_id(database)
                if project_page:
                    payload = read(conn, **params)
                elif card:
                    ref = graph.ref(params["ref"], memory)
                    scope = params.get("project")
                    if scope is not None:
                        memory.require_project(conn, memory.identifier(scope, "project"))
                    if graph.node_state(conn, ref) is None:
                        raise memory.NotFoundError("Unknown graph node: " + ref)
                    record = graph.node(conn, ref, memory, counts_only=params.get("full") != "1")
                    if scope is not None and record["node_type"] == "entity":
                        record["project_ids"] = recall.entity_projects(conn, ref, record["kind"], ["confirmed"])
                    if scope is not None and scope not in record["project_ids"]:
                        raise memory.NotFoundError("No such node in this project: " + ref)
                    if mode == "diagram":
                        if record["node_type"] != "entry" or record["kind"] != "task" or not record["project_ids"]:
                            raise memory.MemoryError("A checkpoint diagram requires a project task")
                        return 200, dict(workspace=workspace, store_id=store_id,
                                         checkpoints=_checkpoint_page(conn, record, params))
                    if params.get("full") != "1":
                        measurements.preview_rows(conn, record["node_type"], record["native_id"], record["sources"])
                    payload = {"card": record, "memberships": []}
                    summary = record.get("summary") or ""
                    _set_preview(payload, summary, "summary_excerpt")
                    if payload["summary_excerpt"] == summary:
                        del payload["summary_excerpt"]
                    legacy = _legacy_research_result(record)
                    if legacy:
                        payload["research_result"] = legacy
                        _set_preview(payload, legacy["observations"], "result_excerpt")
                    schema = conn.execute("PRAGMA user_version").fetchone()[0]
                    annotate_artifact_sources(conn, record["sources"], scope, schema)
                    if record["node_type"] == "entry" and record["kind"] == "task" and record["project_ids"]:
                        cp_page = _checkpoint_page(conn, record, params, schema=schema)
                        if cp_page is not None:
                            payload["checkpoints"] = cp_page
                            payload["checkpoint_cli"] = shlex.join(["richi", *store])
                    if record["node_type"] == "entry" and schema >= 4 and not graph.is_artifact_draft(conn):
                        membership = conn.execute(
                            "SELECT entry_id AS id, project_id, role, state, source_ref, task_id FROM tracker_items "
                            "WHERE entry_id = ? AND (? IS NULL OR project_id = ?) ORDER BY project_id",
                            (record["native_id"], scope, scope))
                        payload["memberships"] = [dict(row) for row in membership]
                        annotate(conn, payload["memberships"], scope)
                        payload["history"] = tracker.history(conn, record["native_id"], project=scope, limit=20)
                        if record["kind"] == "task" and schema >= 5:
                            payload["board"] = tracker.board_card(conn, record["native_id"])
                            if payload["board"] and payload["board"].get("result"):
                                _set_preview(payload, payload["board"]["result"], "result_excerpt")
                            if editing and scope and payload["board"] and payload["memberships"]:
                                try:
                                    payload["task_rules"] = tracker.board_rules(
                                        conn, workspace, scope, record["native_id"], "human:local", "task-review")
                                except memory.MemoryError as exc:
                                    payload["task_rules_problem"] = str(exc)
                        if record["kind"] == "task":
                            payload["stickers"] = tracker.list_items(conn, scope, "all", source_ref=ref, limit=5)
                            if not scenario_tasks.is_scenario_run_tags(record.get("tags")):
                                runs_bundle = scenario_tasks.runs_for_task(conn, record["native_id"], project_id=scope)
                                payload["scenario_runs"] = runs_bundle["runs"]
                                payload["scenario_runs_total"] = runs_bundle["total"]
                            if params.get("thought"):
                                thought = memory.identifier(params["thought"], "thought")
                                row = conn.execute("""
                                    SELECT e.id, e.title, i.project_id AS project, i.task_id
                                    FROM tracker_items i JOIN entries e ON e.id=i.entry_id
                                    WHERE i.entry_id=? AND i.role='todo' AND i.source_ref=?
                                    AND (? IS NULL OR i.project_id=?)""", (thought, ref, scope, scope)).fetchone()
                                if row:
                                    payload["stickers"]["focused"] = dict(row)
                elif board:
                    columns = {}
                    for stage in board_stages:
                        columns[stage] = tracker.list_items(conn, project=params.get("project"), view=stage,
                            query=params.get("query"), limit=params.get("limit", 15), offset=params.get(stage + "_offset", 0))
                    scope = params.get("project")
                    queued = tracker.list_items(conn, scope, "backlog", query=params.get("query"),
                                                limit=2, unselected=True)
                    for page in (*columns.values(), queued):
                        annotate(conn, page["items"], scope)
                    scenario_tasks.annotate_tracker_tasks(
                        conn, [it for page in (*columns.values(), queued) for it in page["items"]], project=scope
                    )
                    payload = {"columns": columns, "queue": queued}
                else:
                    payload = tracker.list_items(conn, **params)
                    annotate(conn, payload["items"], params.get("project"))
                    scenario_tasks.annotate_tracker_tasks(conn, payload["items"], project=params.get("project"))
                payload.update(editing=editing, workspace=workspace,
                               board_available=conn.execute("PRAGMA user_version").fetchone()[0] >= 5,
                               store_id=store_id,
                               projects=[dict(row) for row in conn.execute(
                                   "SELECT id,name FROM projects ORDER BY name COLLATE NOCASE,id")])
            else:
                if not require_edit_key():
                    return None
                if action in {"task-rule-add", "task-rules-delete"}:
                    return 200, _change_task_rules(conn, workspace, action, params)
                payload = tracker.command(conn, action, params, experiment=experiment,
                                          task_files=task_files, review_error=review_error)
        if reading and card and isinstance(payload.get("checkpoints"), dict) and "_pending_resume" in payload["checkpoints"]:
            from . import checkpoints
            pending_resume = payload["checkpoints"].pop("_pending_resume")
            payload["checkpoints"]["resume"] = checkpoints.finish_resume(pending_resume, settings, store=store)
    except memory.MemoryError as exc:
        code = exc.code or "invalid_request"
        status = {"not_found": 404, "conflict": 409, "migration_required": 409}.get(code, 400)
        problem = {"error": str(exc), "code": code}
        if code == "conflict":
            details = getattr(exc, "details", {}) or {}
            for key in ("task_id", "board_stage", "owner", "revision"):
                if key in details:
                    problem[key] = details[key]
        if code == "migration_required":
            problem["migration_command"] = shlex.join(["richi", *store, "migrate"])
        return status, problem
    except (sqlite3.Error, OSError) as exc:
        busy = memory._store_busy(exc)
        return 503, {"error": "The store is busy" if busy else "The store is unavailable",
                     "code": "busy" if busy else "unavailable"}
    return 200, payload
