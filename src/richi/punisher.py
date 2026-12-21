"""Read-only, bounded maintenance candidates. No inference, repair, or source I/O.

The caller supplies a SQLite read transaction. A project selects entry membership
and only direct, confirmed, sourced entity -> project ``used_in`` edges. Database
integrity checks remain global and are labelled separately from scoped inspection.
"""

from collections import Counter, defaultdict
from datetime import date, datetime, timezone
import hashlib
import json
import unicodedata

from . import freshness
from .output import rendered as _render


RECORD_SCAN_LIMIT = 5000
EDGE_SCAN_LIMIT = 10000
GROUP_MEMBER_LIMIT = 8
INTEGRITY_MESSAGE_LIMIT = 20
LEVEL_ORDER = {"error": 0, "review": 1, "info": 2}
STATES = {"confirmed", "hypothesis", "superseded"}


def _rows(conn, sql, params=()):
    cursor = conn.execute(sql, params)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def _short(value, limit=220):
    value = str(value)
    return value if len(value) <= limit else value[:limit] + "…"


def _normal(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _valid_source(item):
    return (isinstance(item, dict) and isinstance(item.get("reference"), str)
            and bool(item["reference"].strip()))


def _source_list(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return [], False
    if not isinstance(value, list):
        return [], False
    return [item for item in value if _valid_source(item)], all(_valid_source(item) for item in value)


def _when(value):
    if not isinstance(value, str):
        raise ValueError("timestamp is not a string")
    if len(value) == 10:
        return date.fromisoformat(value)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return parsed.astimezone(timezone.utc).date()


def _card(record):
    result = {
        "ref": record["ref"], "title": _short(record.get("title", record["id"])),
        "knowledge_state": record.get("knowledge_state"),
        "project_ids": record.get("project_ids", [])[:8],
    }
    if len(str(record.get("title", ""))) > 220:
        result["title_truncated"] = True
    if len(record.get("project_ids", [])) > 8:
        result["project_ids_omitted"] = len(record["project_ids"]) - 8
    return result


def _group(code, reason, records, *, full_refs=False, **details):
    records = sorted(records, key=lambda record: record["ref"])
    sample = records[:GROUP_MEMBER_LIMIT]
    members = [_card(record) for record in sample]
    return {"code": code, "level": "review", "reason": reason,
            "refs": [record["ref"] for record in (records if full_refs else sample)],
            "details": dict(details, member_count=len(records), members=members,
                            omitted_members=max(0, len(records) - len(members)))}


def _fit(response, offset, limit, maximum):
    """Fit a page to the actual CLI JSON budget without cutting an identifier."""
    findings = response["findings"]
    response["candidate_count"] = len(findings)
    page = findings[offset:offset + limit]
    response["offset"] = offset
    response["findings"] = page
    response["budget"] = {"max_chars": maximum, "output_chars": 0, "omitted_findings": 0}

    def measure():
        consumed = len(response["findings"]) + int("oversized" in response)
        following = offset + consumed
        response["next_offset"] = following if following < len(findings) else None
        response["budget"]["omitted_findings"] = response["candidate_count"] - len(response["findings"])
        response["truncated"] = bool(
            not response["coverage"]["complete"] or response["budget"]["omitted_findings"]
            or response["health"]["integrity_messages_truncated"]
            or response["health"]["foreign_keys"]["samples_omitted"]
            or response.get("finding_counts_omitted", False)
            or any(item.get("details", {}).get("omitted_members")
                   or item.get("details", {}).get("alias_truncated") for item in response["findings"])
            or any(member.get("title_truncated") or member.get("project_ids_omitted")
                   for item in response["findings"] for member in item.get("details", {}).get("members", []))
        )
        for _ in range(8):
            size = len(_render(response))
            if response["budget"]["output_chars"] == size:
                return size
            response["budget"]["output_chars"] = size
        return len(_render(response))

    if page and measure() > maximum:
        # Find the longest fitting prefix without repeatedly rendering a large
        # page for each single finding removed.
        low, high = 0, len(page)
        while low + 1 < high:
            middle = (low + high) // 2
            response["findings"] = page[:middle]
            if measure() <= maximum:
                low = middle
            else:
                high = middle
        response["findings"] = page[:low]
        if not low:
            first = page[0]
            response["oversized"] = {"offset": offset, "code": first["code"], "level": first["level"],
                                     "refs": list(first["refs"]), "omitted_refs": 0}
    # Diagnostic samples are optional; the full violation count is retained.
    while response["health"]["foreign_keys"]["samples"] and measure() > maximum:
        response["health"]["foreign_keys"]["samples"].pop()
        response["health"]["foreign_keys"]["samples_omitted"] += 1
    if measure() > maximum:
        response.pop("notes", None)
    if measure() > maximum:
        response["health"]["integrity_messages_truncated"] = True
        response["health"]["integrity"] = []
    if measure() > maximum:
        response["finding_counts_omitted"] = True
        response["finding_counts"] = {}
    if measure() > maximum:
        # Extremely small budget plus unusually long project ID. Counts and
        # scope/coverage remain; only descriptive, nonessential metadata goes.
        response["coverage"].pop("scope_rule", None)
        response["coverage"].pop("source_content_checked", None)
    oversized = response.get("oversized")
    while oversized and oversized["refs"] and measure() > maximum:
        oversized["refs"].pop()
        oversized["omitted_refs"] += 1
    size = measure()
    if size > maximum:
        raise ValueError("Punisher metadata could not fit max_chars; increase the budget")
    return response


def punisher(conn, args, api):
    """Return bounded maintenance diagnostics without changing stored knowledge."""
    limit = getattr(args, "limit", 20)
    offset = getattr(args, "offset", 0)
    maximum = getattr(args, "max_chars", 16000)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise api.MemoryError("Punisher limit must be between 1 and 200")
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 2**63 - 1:
        raise api.MemoryError("Punisher offset must be a nonnegative 64-bit integer")
    if not isinstance(maximum, int) or isinstance(maximum, bool) or not 2000 <= maximum <= 100000:
        raise api.MemoryError("max_chars must be between 2000 and 100000")
    return _fit(_inspect(conn, args, api), offset, limit, maximum)


def _inspect(conn, args, api, *, full_group_refs=False):
    raw_stale_days = getattr(args, "stale_days", None)
    summary_warn_chars = getattr(args, "summary_warn_chars", 6000)
    if raw_stale_days is not None and (
            not isinstance(raw_stale_days, int) or isinstance(raw_stale_days, bool) or not 1 <= raw_stale_days <= 36500):
        raise api.MemoryError("stale_days must be between 1 and 36500")
    if (not isinstance(summary_warn_chars, int) or isinstance(summary_warn_chars, bool)
            or not 1 <= summary_warn_chars <= 1000000):
        raise api.MemoryError("summary_warn_chars must be an integer between 1 and 1000000")
    raw_as_of = getattr(args, "as_of", None)
    try:
        as_of = date.fromisoformat(raw_as_of) if raw_as_of is not None else datetime.now(timezone.utc).date()
        if raw_as_of is not None and as_of.isoformat() != raw_as_of:
            raise ValueError("non-canonical date")
    except (TypeError, ValueError):
        raise api.MemoryError("as_of must be an ISO date (YYYY-MM-DD)")
    project = getattr(args, "project", None)
    if project is not None:
        project = api.identifier(project, "project")
        api.require_project(conn, project)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in api.SUPPORTED_VERSIONS:
        raise api.MemoryError("Unsupported database schema for Punisher; no migration was attempted")
    freshness_store = freshness.load_store(conn)
    eff_settings = freshness.effective_workspace_settings(freshness_store, project)
    stale_days = raw_stale_days if raw_stale_days is not None else eff_settings["defaults"]["living_confirmed"]["ttl_days"]

    tables = ("projects", "entries", "relations") + (("entities", "graph_edges") if version >= 2 else ())
    totals = {}
    for table in tables:
        # All interpolated table names are constants from the tuple above.
        totals[table] = conn.execute("SELECT\n    count(*)\nFROM " + table + "\n;").fetchone()[0]
    integrity = [row[0] for row in conn.execute("PRAGMA integrity_check(%d)" % INTEGRITY_MESSAGE_LIMIT)]
    integrity_ok = integrity == ["ok"]
    foreign_count, foreign_samples = 0, []
    for row in conn.execute("PRAGMA foreign_key_check"):
        foreign_count += 1
        if len(foreign_samples) < 3:
            foreign_samples.append({"table": row[0], "rowid": row[1], "parent": row[2], "constraint": row[3]})

    findings = []

    def add(code, level, reason, ref=None, **details):
        value = {"code": code, "level": level, "reason": reason, "refs": [ref] if ref else []}
        if details:
            value["details"] = details
        findings.append(value)

    if not integrity_ok:
        add("sqlite_integrity", "error", "SQLite integrity_check reported a database inconsistency.")
    if foreign_count:
        add("foreign_key_violation", "error", "Database-wide foreign key violations were found.", count=foreign_count)
    from . import checkpoints
    checkpoint_integrity_ok = True
    try:
        checkpoints.validate_store(conn, api)
    except api.MemoryError as exc:
        checkpoint_integrity_ok = False
        add("corrupt_checkpoint_metadata", "error", _short(exc, 300))

    checkpoint_projects = defaultdict(set)
    if checkpoint_integrity_ok:
        for pid, tid, point in checkpoints.current_points(conn, project):
            checkpoint_projects[tid].add(pid)
            if point["status"] != "in_progress":
                continue
            age = (as_of - date.fromisoformat(point["created_at"][:10])).days
            if age >= stale_days:
                add("stale_checkpoint", "review", "An experiment has no new checkpoint within the review period.",
                    "entry:" + tid, project=pid, topic=point["topic"], checkpoint=point["id"], age_days=age)

    raw_edges = _rows(conn, """
SELECT
    *
FROM graph_edges
ORDER BY id
LIMIT ?
;""", (EDGE_SCAN_LIMIT,)) if version >= 2 else []
    entities = _rows(conn, """
SELECT
    *
FROM entities
ORDER BY id
LIMIT ?
;""", (RECORD_SCAN_LIMIT,)) if version >= 2 else []
    entries_sql = """
SELECT
    e.*
FROM entries e
WHERE 1=1
"""
    params = []
    if project is not None:
        entries_sql += """    AND EXISTS (
        SELECT
            1
        FROM entry_projects ep
        WHERE 1=1
            AND ep.entry_id = e.id
            AND ep.project_id = ?
    )
"""
        params.append(project)
    entries_sql += "ORDER BY e.id\nLIMIT ?\n;"
    entries = _rows(conn, entries_sql, (*params, RECORD_SCAN_LIMIT))
    entry_total = conn.execute("""
SELECT
    count(*)
FROM entries e
WHERE 1=1
    AND EXISTS (
        SELECT
            1
        FROM entry_projects ep
        WHERE 1=1
            AND ep.entry_id = e.id
            AND ep.project_id = ?
    )
;""", (project,)).fetchone()[0] if project is not None else totals["entries"]
    raw_relations = _rows(conn, """
SELECT
    *
FROM relations
WHERE 1=1
    AND (? IS NULL OR from_project = ? OR to_project = ?)
ORDER BY id
LIMIT ?
;""", (project, project, project, RECORD_SCAN_LIMIT))
    relation_total = conn.execute("""
SELECT
    count(*)
FROM relations
WHERE 1=1
    AND (? IS NULL OR from_project = ? OR to_project = ?)
;""", (project, project, project)).fetchone()[0]

    # Sources are parsed before using edges for scope. Malformed/empty evidence
    # cannot silently turn a related entity into this project's own concept.
    scopes = defaultdict(set)
    tool_scopes = defaultdict(set)
    entry_proj_map = defaultdict(list)
    if freshness._table_exists(conn, "entry_projects"):
        for eid, pid in conn.execute("SELECT entry_id, project_id FROM entry_projects ORDER BY entry_id, project_id"):
            entry_proj_map[eid].append(pid)
    artifact_scopes = defaultdict(set)
    if freshness._table_exists(conn, "artifact_projects"):
        for ent_id, pid in conn.execute("SELECT entity_id, project_id FROM artifact_projects"):
            artifact_scopes["entity:" + ent_id].add(pid)
    for edge in raw_edges:
        valid_sources, sources_well_formed = _source_list(edge["sources"])
        if edge["knowledge_state"] == "confirmed" and valid_sources and sources_well_formed:
            if (edge["kind"] == "used_in" and edge["from_ref"].startswith("entity:")
                    and edge["to_ref"].startswith("project:")):
                scopes[edge["from_ref"]].add(edge["to_ref"][len("project:"):])
            elif (edge["kind"] == "uses_tool" and edge["from_ref"].startswith("entry:")
                    and edge["to_ref"].startswith("entity:")):
                from_eid = edge["from_ref"][6:]
                st_row = conn.execute("SELECT knowledge_state FROM entries WHERE id = ?", (from_eid,)).fetchone()
                if st_row and st_row[0] == "confirmed":
                    for pid in entry_proj_map.get(from_eid, ()):
                        tool_scopes[edge["to_ref"]].add(pid)
    scoped_entities = [record for record in entities if project is None or project in scopes["entity:" + record["id"]]]
    records = []
    for family, members in (("entry", entries), ("entity", scoped_entities)):
        for record in members:
            record["ref"] = family + ":" + record["id"]
            record["family"] = family
            if family == "entity":
                record["project_ids"] = sorted(scopes[record["ref"]])
                kind = record.get("kind")
                if kind == "artifact":
                    record["_freshness_pids"] = sorted(artifact_scopes[record["ref"]])
                elif kind == "tool":
                    record["_freshness_pids"] = sorted(scopes[record["ref"]] | tool_scopes[record["ref"]])
                else:
                    record["_freshness_pids"] = record["project_ids"]
            else:
                record["project_ids"] = list(entry_proj_map.get(record["id"], ()))
                record["_freshness_pids"] = record["project_ids"]
            records.append(record)
    selected = {record["ref"] for record in records}
    if project is not None:
        selected.add("project:" + project)
    scoped_edges = [edge for edge in raw_edges if project is None or edge["from_ref"] in selected or edge["to_ref"] in selected]

    all_scanned = {}
    for family, members in (("entry", entries), ("entity", entities)):
        for record in members:
            all_scanned[family + ":" + record["id"]] = record
    knowledge_counts = Counter(record["knowledge_state"] for record in records)
    exact_content = defaultdict(list)
    aliases = defaultdict(dict)

    def inspect_source_and_dates(record, ref, is_relation=False):
        state = record.get("knowledge_state")
        if state not in STATES:
            add("invalid_knowledge_state", "error", "Record has an unsupported knowledge state.", ref, state=_short(state))
        raw = record.get("sources", "[]")
        if is_relation:
            source = record.get("source")
            good_sources = [{"reference": source}] if isinstance(source, str) and source.strip() else []
            well_formed = source is None or isinstance(source, str)
        else:
            good_sources, well_formed = _source_list(raw)
        if not well_formed:
            add("malformed_sources", "error", "Sources are not a valid array of reference objects.", ref)
        git_indices = []
        for index, source in enumerate(good_sources if well_formed else [], 1):
            if "git" not in source:
                continue
            from . import git_evidence
            try:
                git_evidence.validate_anchor(source)
                git_indices.append(index)
            except ValueError as exc:
                add("invalid_git_anchor", "error", "Git source metadata is invalid; no repository was read.",
                    ref, source_index=index, error=_short(exc))
        if git_indices:
            add("git_evidence_available", "info", "Captured Git evidence can be checked explicitly; this is not a stale-knowledge finding.",
                ref, source_indices=git_indices, source_content_checked=False,
                check_arguments=["sources", "git-check", "--ref", ref])
        if not good_sources:
            add("missing_sources", "error" if state == "confirmed" else "info",
                "Confirmed knowledge lacks a source reference." if state == "confirmed"
                else "No source is recorded; this state does not assert confirmed knowledge.", ref,
                knowledge_state=state)
        verified = record.get("verified_at")
        ev = freshness.evaluate_record(
            record, ref, freshness_store, as_of=as_of, stale_days_override=raw_stale_days,
            project_ids=record.get("_freshness_pids", record.get("project_ids")),
        )
        status = ev["status"]
        if status == "invalid_date":
            add("invalid_verification_date", "error", "verified_at is not a valid ISO date or timezone-aware timestamp.", ref,
                verified_at=_short(verified))
        elif status == "future_date":
            add("verification_after_as_of", "review", "Verification is later than the report date; check chronology or as_of.", ref,
                verified_at=verified, age_days=ev["age_days"])
        elif status == "unverified":
            add("verification_date_missing", "review", "No verification date is recorded; relevance needs a contextual check.", ref)
        elif status == "stale":
            add("verification_age", "review", "Recorded verification is old; age alone does not invalidate this knowledge.", ref,
                verified_at=verified, age_days=ev["age_days"], ttl_days=ev["ttl_days"],
                freshness_class=ev["class"], policy_source=ev["policy_source"], expires_at=ev["expires_at"])
        elif status == "quarantine_expired":
            add("hypothesis_quarantine_expired", "review",
                "Unconfirmed hypothesis has exceeded its quarantine window; review, snooze, or archive it.", ref,
                anchor_date=ev["anchor_date"], age_days=ev["age_days"], ttl_days=ev["ttl_days"],
                freshness_class=ev["class"], policy_source=ev["policy_source"])

    for record in records:
        ref = record["ref"]
        inspect_source_and_dates(record, ref)
        if record["knowledge_state"] != "confirmed":
            add("nonconfirmed_knowledge", "info", "This state is intentional context, not a defect or deletion candidate.", ref,
                knowledge_state=record["knowledge_state"])
        if version >= 2 and not conn.execute("""
SELECT
    1
FROM graph_nodes
WHERE 1=1
    AND ref = ?
;""", (ref,)).fetchone():
            add("graph_node_missing", "error", "The record has no graph registry node.", ref)
        summary = record.get("summary")
        if isinstance(summary, str) and len(summary) > summary_warn_chars:
            read_arguments = [record["family"], "get"]
            if record["id"].startswith("-"):
                read_arguments.append("--")
            read_arguments.append(record["id"])
            add("long_summary", "review" if record["knowledge_state"] == "confirmed" else "info",
                "Read the full record and review whether current state and details would benefit from separation. "
                "Length alone does not establish mixed history, outdated knowledge, or reduced quality.",
                ref, summary_chars=len(summary), threshold_chars=summary_warn_chars, kind=record["kind"],
                knowledge_state=record["knowledge_state"],
                read_arguments=read_arguments)
        if isinstance(summary, str) and summary.strip():
            # The complete exact string is the key: titles, whitespace, and
            # scopes are not normalized into an assumed semantic duplicate.
            exact_content[(record["family"], record["kind"], summary)].append(record)
        try:
            names = json.loads(record["aliases"])
        except (TypeError, ValueError):
            names = None
        if not isinstance(names, list) or any(not isinstance(name, str) or not name.strip() for name in names):
            add("malformed_aliases", "error", "Aliases are not a valid list of nonempty strings.", ref)
        else:
            for name in names:
                aliases[_normal(name)][ref] = record
        if record["family"] == "entity" and not conn.execute("""
SELECT
    1
FROM graph_edges
WHERE 1=1
    AND (from_ref = ? OR to_ref = ?)
LIMIT 1
;""", (ref, ref)).fetchone():
            add("orphan_entity", "review", "No explicit incoming or outgoing edge exists; an isolated concept may still be useful.", ref)
        if record["family"] == "entry" and record["id"] in checkpoint_projects:
            finished = record.get("work_state") in {"done", "implemented", "merged", "released"}
            if not finished and version >= 5 and freshness._table_exists(conn, "tracker_board"):
                b_row = conn.execute("SELECT stage FROM tracker_board WHERE task_id = ?", (record["id"],)).fetchone()
                finished = bool(b_row and b_row[0] == "done")
            if finished:
                open_by_proj = {}
                for pid in sorted(checkpoint_projects[record["id"]]):
                    cp_ready = checkpoints.readiness(conn, record["id"], pid)
                    if cp_ready is not None and not cp_ready["ready_to_close"]:
                        open_by_proj[pid] = {
                            "unfinished_topics": cp_ready["unfinished_topics"][:8],
                            "needs_recheck_topics": cp_ready["needs_recheck_topics"][:8],
                        }
                if open_by_proj:
                    add("finished_task_open_checkpoints", "review",
                        "Task is marked finished while topic checkpoints remain unfinished or require rechecking.",
                        ref, projects=open_by_proj)

    for (family, kind, summary), members in exact_content.items():
        if len(members) < 2:
            continue
        findings.append(_group("exact_content_candidate",
                               "Current summaries match exactly within one family and kind; review scope and evidence before any consolidation.",
                               members, full_refs=full_group_refs, family=family, kind=kind,
                               summary_sha256=hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                               mixed_states=len({member["knowledge_state"] for member in members}) > 1))
    for alias, members in sorted(aliases.items()):
        if len(members) < 2:
            continue
        group = _group("shared_alias", "Several records use this alias. This is ambiguity, not duplicate evidence.",
                       members.values(), alias=_short(alias), alias_truncated=len(alias) > 220)
        group["level"] = "info"
        findings.append(group)

    for edge in scoped_edges:
        ref = "edge:" + edge["id"]
        inspect_source_and_dates(edge, ref)
        if edge["knowledge_state"] == "confirmed":
            # An incident edge can cross project scope or the record scan cap.
            # Read endpoint *state* directly; do not inspect its full content or
            # silently treat a skipped endpoint as confirmed.
            for endpoint in (edge["from_ref"], edge["to_ref"]):
                if endpoint in all_scanned:
                    continue
                family, _, identity = endpoint.partition(":")
                table = {"entry": "entries", "entity": "entities"}.get(family)
                if table:
                    row = conn.execute("SELECT\n    knowledge_state\nFROM " + table + "\nWHERE 1=1\n    AND id = ?\n;",
                                       (identity,)).fetchone()
                    if row:
                        all_scanned[endpoint] = {"knowledge_state": row[0]}
            endpoints = [endpoint for endpoint in (edge["from_ref"], edge["to_ref"])
                         if endpoint in all_scanned and all_scanned[endpoint]["knowledge_state"] != "confirmed"]
            if endpoints:
                add("confirmed_edge_nonconfirmed_endpoint", "review",
                    "A confirmed edge touches nonconfirmed knowledge; default confirmed-only traversal may omit it. This is not proof the edge is wrong.",
                    ref, endpoints=endpoints)
    for relation in raw_relations:
        inspect_source_and_dates(relation, "relation:" + relation["id"], is_relation=True)

    complete = (len(entries) == entry_total and len(entities) == totals.get("entities", 0)
                and len(raw_edges) == totals.get("graph_edges", 0) and len(raw_relations) == relation_total)
    findings.sort(key=lambda item: (LEVEL_ORDER[item["level"]], item["code"], item["refs"]))
    counts = dict(sorted(Counter(item["code"] for item in findings).items()))
    response = {
        "schema_version": version, "as_of": as_of.isoformat(), "project": project, "stale_days": stale_days,
        "summary_warn_chars": summary_warn_chars,
        "health": {
            "scope": "database", "status": "ok" if integrity_ok and not foreign_count and checkpoint_integrity_ok else "error",
            "integrity": [_short(message, 300) for message in integrity],
            "integrity_messages_truncated": (len(integrity) >= INTEGRITY_MESSAGE_LIMIT
                                             or any(len(message) > 300 for message in integrity)),
            "foreign_keys": {"count": foreign_count, "samples": foreign_samples,
                             "samples_omitted": foreign_count - len(foreign_samples)},
            "counts": totals,
        },
        "coverage": {
            "complete": complete, "scope_rule": "entry membership; entity direct confirmed sourced used_in; incident explicit edges",
            "scanned": {"entries": len(entries), "entities": len(entities), "edges": len(raw_edges), "relations": len(raw_relations)},
            "eligible_entries": entry_total,
            "inspected": {"entries": len(entries), "entities": len(scoped_entities), "edges": len(scoped_edges), "relations": len(raw_relations)},
            "limits": {"records_per_table": RECORD_SCAN_LIMIT, "edges": EDGE_SCAN_LIMIT},
            "source_content_checked": False,
        },
        "knowledge_states": dict(sorted(knowledge_counts.items())), "finding_counts": counts, "findings": findings,
        "notes": ["Review/info findings are candidates, not defects. No records were changed.",
                  "Integrity is database-wide; maintenance candidates use the stated scope. Source paths/content were not checked."],
    }
    return response


def workspace_map_report(conn, api, *, database=None, as_of=None):
    """Timestamp the snapshot before the first transaction read, independently of scan duration."""
    observed_at = datetime.now(timezone.utc).isoformat()
    api.backend(conn)
    report = map_report(conn, api, database=database, as_of=as_of)
    report["observed_at"] = observed_at
    return report


def map_report(conn, api, *, database=None, as_of=None):
    """Count findings before CLI truncation; reveal only a few example refs per group."""
    from types import SimpleNamespace

    report = _inspect(conn, SimpleNamespace(as_of=as_of), api, full_group_refs=True)
    groups = {}
    levels = Counter()
    structural_actionable = 0
    stale_refs = set()
    quarantine_refs = set()
    unverified_refs = set()
    unverified_drift_refs = set()
    structural_signature = hashlib.sha256()
    full_signature = hashlib.sha256()
    for finding in report["findings"]:
        level, code, refs = finding["level"], finding["code"], finding["refs"]
        levels[level] += 1
        group = groups.setdefault((level, code), {"level": level, "code": code, "count": 0, "refs": []})
        group["count"] += 1
        group["refs"].extend(refs[:3 - len(group["refs"])])
        if level != "info":
            identity = [level, code, refs]
            details = finding.get("details", {})
            identity.extend(details.get(key) for key in ("member_count", "summary_sha256", "count", "endpoints"))
            encoded = json.dumps(identity, ensure_ascii=True).encode("ascii")
            full_signature.update(encoded)
            if code == "verification_age":
                stale_refs.update(refs)
            elif code == "hypothesis_quarantine_expired":
                quarantine_refs.update(refs)
            else:
                if code == "verification_date_missing":
                    unverified_refs.update(refs)
                structural_actionable += 1
                structural_signature.update(encoded)

    store = freshness.load_store(conn)
    eff = freshness.effective_workspace_settings(store)
    git_drift = 0
    decision_git_drift = 0
    if database is not None:
        cache = freshness.load_cache(database, conn=conn)
        if cache:
            drift_identities = []
            for ref, cached in sorted(cache.get("records", {}).items()):
                if not isinstance(cached, dict) or not cached.get("results"):
                    continue
                family, _, ident = ref.partition(":")
                table = {"entry": "entries", "entity": "entities", "edge": "graph_edges"}.get(family)
                if not table or not freshness._table_exists(conn, table):
                    continue
                cur = conn.execute("SELECT * FROM " + table + " WHERE id = ?", (ident,))
                raw_row = cur.fetchone()
                if not raw_row:
                    continue
                rec = dict(zip([c[0] for c in cur.description], raw_row))
                git_res = freshness.cached_git_for(ref, rec, cache)
                if not git_res:
                    continue
                pids = freshness.freshness_project_ids(conn, ref, rec)
                ev = freshness.evaluate_record(rec, ref, store, as_of=report["as_of"],
                                               git_results=git_res, project_ids=pids)
                if ev["status"] != "git_drift":
                    continue
                stale_refs.discard(ref)
                quarantine_refs.discard(ref)
                if ref in unverified_refs:
                    unverified_drift_refs.add(ref)
                git_drift += 1
                if family == "entry" and rec.get("kind") in ("decision", "procedure"):
                    decision_git_drift += 1
                drifted_paths = (ev.get("git_summary") or {}).get("drifted_paths") or []
                drift_identities.append([ref, drifted_paths])
            if drift_identities:
                full_signature.update(json.dumps(["git_drift", drift_identities], ensure_ascii=True).encode("ascii"))

    freshness_stale = len(stale_refs)
    freshness_quarantine = len(quarantine_refs)
    threshold = eff["notify_threshold"]
    notify_drift = eff["notify_on_decision_git_drift"]
    total_freshness = freshness_stale + freshness_quarantine + git_drift
    freshness_should_notify = bool(
        (threshold > 0 and total_freshness >= threshold)
        or (notify_drift and decision_git_drift >= 1)
    )
    freshness_summary = {
        "stale": freshness_stale,
        "quarantine_expired": freshness_quarantine,
        "git_drift": git_drift,
        "decision_git_drift": decision_git_drift,
        "total": total_freshness,
        "structural_actionable": structural_actionable,
        "unverified_git_drift_overlap": len(unverified_drift_refs),
        "notify_threshold": threshold,
        "notify_on_decision_git_drift": notify_drift,
        "should_notify": freshness_should_notify,
    }
    full_sig = full_signature.hexdigest()
    notif_sig = full_sig if freshness_should_notify else structural_signature.hexdigest()
    return {"checked_at": datetime.now(timezone.utc).isoformat(), "as_of": report["as_of"], "coverage": report["coverage"],
            "health": report["health"]["status"], "groups": list(groups.values()),
            "actionable": levels["review"] + levels["error"], "info": levels["info"],
            "freshness_summary": freshness_summary,
            "notification_signature": notif_sig,
            "signature": full_sig}
