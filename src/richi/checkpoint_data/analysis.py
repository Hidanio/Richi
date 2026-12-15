"""Read-only comparisons and dependency analysis over a scoped checkpoint journal."""

from collections import deque
from decimal import Context, Decimal, DecimalException, Inexact, Subnormal, localcontext
import heapq
import json

from ..entity_scope import entity_projects
from .index import UNFINISHED_STATUSES

_DIFF_SCALARS = ("topic", "branch_from", "stage", "status", "summary", "why", "by", "experiment",
                 "cleanup_experiment", "next_step", "revisit_when", "reopen_reason")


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
        # Exact subtraction only. Bound both the coefficient and exponent,
        # including normalization, independently of the caller's context.
        with localcontext(Context(prec=256, Emin=-999999, Emax=999999)) as ctx:
            ctx.traps[Inexact] = ctx.traps[Subnormal] = True
            diff = a - b
            if diff == 0:
                return "0"
            if abs(diff.adjusted()) <= 24 and diff.as_tuple().exponent >= -24:
                text = format(diff, "f")
                if "." in text:
                    text = text.rstrip("0").rstrip(".") or "0"
            else:
                text = str(diff.normalize())
    except DecimalException:
        return None
    return ("+" + text) if diff > 0 else text


def _extract_measurements(point):
    return [{"metric": m["metric"], "value": m["value"], "unit": m["unit"], "sample": m["sample"],
             **_source_summary(src)}
            for src in point.get("sources", ()) for m in src.get("measurements", ())]


def _diff_measurements(before_point, after_point):
    before_rows = _extract_measurements(before_point)
    after_rows = _extract_measurements(after_point)
    paired_after_for_before = {}
    used_after = set()

    # A single report can move between revisions. With multiple reports,
    # match only within one reference and location, even for equal values.
    single_source = len(before_point["sources"]) == len(after_point["sources"]) == 1

    def buckets(rows, used, fields):
        grouped = {}
        for index, row in enumerate(rows):
            if index in used:
                continue
            source = () if single_source else (json.dumps(_source_summary(row), sort_keys=True),)
            key = source + tuple(row[field] for field in fields)
            grouped.setdefault(key, []).append(index)
        return grouped

    # Reserve exact duplicate rows before pairing changed values. Pair
    # different samples only if there is a single possible comparison.
    dimensions = ("metric", "unit", "sample", "value")
    for size in (4, 3, 2):
        before = buckets(before_rows, paired_after_for_before, dimensions[:size])
        after = buckets(after_rows, used_after, dimensions[:size])
        for key, old in before.items():
            new = after.get(key, ())
            if size == 2 and not (len(old) == len(new) == 1):
                continue
            for b_idx, a_idx in zip(old, new):
                paired_after_for_before[b_idx] = a_idx
                used_after.add(a_idx)

    def observation(row):
        return dict(_source_summary(row), value=row["value"], sample=row["sample"])

    changes = []
    unchanged = 0
    for b_idx, b_row in enumerate(before_rows):
        match_idx = paired_after_for_before.get(b_idx)
        if match_idx is None:
            changes.append({"change": "removed", "metric": b_row["metric"], "unit": b_row["unit"],
                            "before": observation(b_row), "after": None, "delta": None})
            continue
        a_row = after_rows[match_idx]
        if b_row["value"] == a_row["value"] and b_row["sample"] == a_row["sample"]:
            unchanged += 1
            continue
        changes.append({
            "change": "changed", "metric": a_row["metric"], "unit": a_row["unit"],
            "before": observation(b_row), "after": observation(a_row),
            "delta": _decimal_delta(b_row["value"], a_row["value"]),
        })

    for a_idx, a_row in enumerate(after_rows):
        if a_idx not in used_after:
            changes.append({"change": "added", "metric": a_row["metric"], "unit": a_row["unit"],
                            "before": None, "after": observation(a_row), "delta": None})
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
        elif sorted(json.dumps(s, sort_keys=True) for s in b_list) == sorted(
                json.dumps(s, sort_keys=True) for s in a_list):
            unchanged += len(a_list)
        else:
            modified.append({"reference": ref, "before": b_list, "after": a_list})
    return {"added": added, "removed": removed, "modified": modified, "unchanged_count": unchanged}


def diff_points(journal, before_id, after_id):
    """Compare two checkpoints in the same task and project without modifying state."""
    before = journal.view(before_id)
    after = journal.view(after_id)
    lineage = journal.lineage(before_id, after_id)

    field_changes = {}
    for field in _DIFF_SCALARS:
        b_val = before.get(field)
        a_val = after.get(field)
        if b_val != a_val:
            field_changes[field] = {"before": b_val, "after": a_val}

    def reviewer(point):
        if "confirmation" in point:
            return {k: point["confirmation"].get(k) for k in ("by", "reason")}
        return None

    if reviewer(before) != reviewer(after):
        field_changes["confirmation"] = {"before": reviewer(before), "after": reviewer(after)}
    b_pins, a_pins = before["evidence_revisions"], after["evidence_revisions"]
    evidence_changes = {key: {"before": b_pins.get(key), "after": a_pins.get(key)}
                        for key in sorted(set(b_pins) | set(a_pins)) if b_pins.get(key) != a_pins.get(key)}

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
        "task": journal.task_id, "project": journal.project, "before": before, "after": after,
        "same_topic": before["topic"] == after["topic"], "lineage": lineage,
        "evidence_changes": evidence_changes,
        "identical": (not field_changes and not evidence_changes and not condition_changes and not measurement_changes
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
    from .. import artifact_objects as objects, artifact_shortlinks
    from ..errors import ArtifactError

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


class _ImpactEvidence:
    """An invalidating revision can cite only the correction. Include the evidence it replaced."""

    def __init__(self, conn, points):
        from .. import artifact_workspace

        self.conn = conn
        self.schema = conn.execute("PRAGMA user_version").fetchone()[0]
        self.store = artifact_workspace.metadata(conn, "artifact_store_uuid") if self.schema >= 6 else None
        self.experiments = {"entry:" + pt["experiment"] for pt in points if "experiment" in pt}
        self.refs = self.experiments | {s["reference"] for pt in points for s in pt["sources"]}
        # Parse the full history once, regardless of how many project records we scan.
        self.artifacts = set()
        self.paths = {}
        for ref in self.refs:
            parsed = _parse_artifact_ref(conn, ref, self.store, self.schema)
            if parsed is not None:
                entity, uid, path, uri = parsed
                self.artifacts.add(uri)
                self.paths.setdefault((entity, uid), set()).add(path)

    def matching(self, candidate_refs, *, artifacts_only=False):
        targets = self.artifacts if artifacts_only else self.refs
        matched = set()
        for ref in candidate_refs:
            if ref in targets:
                matched.add(ref)
                continue
            parsed = _parse_artifact_ref(self.conn, ref, self.store, self.schema)
            if parsed is not None:
                entity, uid, path, uri = parsed
                paths = self.paths.get((entity, uid))
                # A version citation covers every file in that version.
                if paths and (path is None or None in paths or path in paths):
                    matched.add(uri)
        return sorted(matched)


def _related_project_records(conn, project, task_id, evidence, limit=25):
    from .. import artifact_shortlinks

    all_entry_refs = {ref for ref in evidence.refs if ref.startswith("entry:") and ref != "entry:" + task_id}
    other_entries = all_entry_refs - evidence.experiments
    artifact_refs = evidence.artifacts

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
        if artifact_refs:
            versions = {"/".join(uri.split("/")[:7]) for uri in artifact_refs}
            needles.update(uid for _, uid in evidence.paths)
            needles.update(artifact_shortlinks.existing_many(conn, artifact_refs | versions).values())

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
            if "entry:" + entry_id in evidence.experiments:
                continue
            refs = [s.get("reference") for s in json.loads(raw_sources or "[]") if isinstance(s, dict)]
            ref_set = {r for r in refs if isinstance(r, str)}
            if evidence.experiments.intersection(ref_set):
                add("entry:" + entry_id, kind, title, state, "cites_experiment", in_project=True)
            if other_entries and other_entries.intersection(ref_set):
                if "entry:" + entry_id not in other_entries:
                    add("entry:" + entry_id, kind, title, state, "shares_entry_source", in_project=True)
            if artifact_refs and evidence.matching(ref_set, artifacts_only=True):
                add("entry:" + entry_id, kind, title, state, "shares_artifact_source", in_project=True)

    if evidence.schema >= 2 and all_entry_refs:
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
        target_head["status"] in UNFINISHED_STATUSES
        or target_head["needs_recheck"]
        or (target["current"] and target["status"] == "rejected")
    ):
        by_topic[target_head["topic"]] = target_head

    # Trace the current heads of prerequisites, even if they are reached
    # through an obsolete pin. Old impact chains describe provenance only.
    heads = {p["topic"]: p for p in all_views.values() if p["current"]}
    parents, children = {}, {}
    pending = list(by_topic)
    while pending:
        topic = pending.pop()
        if topic in parents:
            continue
        parents[topic] = {all_views[cid]["topic"] for cid in heads[topic].get("depends_on", ())}
        for upstream in parents[topic]:
            children.setdefault(upstream, []).append(topic)
            pending.append(upstream)

    ready = [topic for topic, deps in parents.items() if not deps]
    heapq.heapify(ready)
    ordered = []
    while ready:
        current = heapq.heappop(ready)
        if current in by_topic:
            ordered.append({"topic": current, "checkpoint_id": by_topic[current]["id"],
                            "status": by_topic[current]["status"]})
        for child in children.get(current, ()):
            parents[child].remove(current)
            if not parents[child]:
                heapq.heappush(ready, child)
    # Legacy journals can have a cycle. Never suggest an arbitrary order
    # for the cycle or its blocked dependents.
    return ordered, sorted(topic for topic, deps in parents.items() if deps)


def _ancestor_ids(target, all_views):
    ancestors = []
    cursor = target.get("base")
    seen = {target["id"]}
    while cursor is not None and cursor not in seen and cursor in all_views:
        seen.add(cursor)
        ancestors.append(cursor)
        cursor = all_views[cursor].get("base")
    return ancestors


def impact(journal, checkpoint_id, task_meta):
    """Trace direct and transitive dependents of an erroneous, replaced or hypothetical checkpoint."""
    conn, task_id, project = journal.conn, journal.task_id, journal.project
    journal.preload(history=True)
    target = journal.view(checkpoint_id)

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

    evidence = _ImpactEvidence(conn, [target, *(all_views[aid] for aid in ancestors)])
    card = task_meta.get("decision_card")
    card_impact = None
    if card is not None:
        card_refs = [stmt["reference"] for stmt in (*card.get("observations", ()), card.get("recommendation"), card.get("decision"))
                     if isinstance(stmt, dict) and stmt.get("reference")]
        shared = evidence.matching(card_refs)
        erroneous = target["status"] in {"invalid", "rejected"} or not target["current"] or target["needs_recheck"]
        needs_review = bool(shared and erroneous) or (
            target["current"] and target["status"] == "invalid" and card["decision"]["status"] == "accepted"
        )
        card_impact = {"decision_status": card["decision"]["status"], "question": card["question"],
                       "shared_references": shared, "needs_review": needs_review}

    related, related_omitted = _related_project_records(conn, project, task_id, evidence)
    affected_current = [row for row in affected if row["checkpoint"]["current"]]
    erroneous_state = (target["status"] in {"invalid", "rejected"}
                       or not target["current"] or target["needs_recheck"])
    target_head = all_views.get(journal.head(target["topic"]))
    order, blocked = _topological_topics(target, target_head, affected, all_views)

    return {
        "task": task_id, "project": project, "target": target,
        "mode": "erroneous_or_stale" if erroneous_state else "what_if",
        "topic_replacements": topic_replacements, "affected_checkpoints": affected,
        "counts": {"total_affected": len(affected), "current_affected": len(affected_current),
                   "active_risk": sum(1 for row in affected if row["active_risk"]),
                   "migrated_historical": sum(1 for row in affected if row["topic_migrated"]),
                   "related_records": len(related)},
        "remediation_order": order, "remediation_blocked_by_cycle": blocked,
        "task_decision_card": card_impact, "related_records": related, "related_records_omitted": related_omitted,
    }
