"""Metadata selection shared by catalog pages and search suggestions."""

from functools import lru_cache
from heapq import merge
from itertools import groupby, islice
from pathlib import Path

from .artifact_format import valid_uuid
from .errors import ArtifactError


MIGRATION_TARGET = 8
BASE_TABLES = {"projects", "entries", "entry_projects", "relations", "entry_history", "entry_events", "metadata"}
GRAPH_TABLES = {"entities", "graph_nodes", "graph_edges", "entity_history", "edge_history"}
TRACKER_TABLES = {"tracker_items", "tracker_receipts", "tracker_links"}
ARTIFACT_TABLES = {"artifact_catalog", "artifact_versions", "artifact_files", "artifact_blobs",
                   "artifact_projects", "artifact_tasks", "artifact_file_links"}
SCENARIO_TABLES = {"scenario_runs", "scenario_steps", "scenario_events"}
ARTIFACT_VIEWS = {
    "artifact_legacy_links": ("id", "native_id", "from_ref", "to_ref", "kind", "knowledge_state", "origin"),
    "artifact_projected_links": ("id", "from_ref", "to_ref", "kind", "knowledge_state", "origin", "project_id"),
    "graph_links": ("id", "native_id", "from_ref", "to_ref", "kind", "knowledge_state", "origin"),
}


def has_artifact_layout(conn, version):
    """Check the application objects and identities required by this snapshot format."""
    if version not in (4, *range(6, MIGRATION_TARGET + 1)):
        return False
    objects = {"table": set(), "view": set()}
    for kind, name in conn.execute("SELECT type,name FROM sqlite_master WHERE type IN ('table','view')"):
        objects[kind].add(name)
    required = BASE_TABLES | GRAPH_TABLES | ARTIFACT_TABLES
    tracker = TRACKER_TABLES | {"tracker_board"}
    if version >= 6:
        required |= tracker
    elif tracker & (objects["table"] | objects["view"]):
        return False
    if version >= 7:
        required.add("artifact_task_events")
        if "artifact_active_tasks" not in objects["view"]:
            return False
    elif {"artifact_task_events", "artifact_active_tasks"} & (objects["table"] | objects["view"]):
        return False
    if version >= 8:
        required |= SCENARIO_TABLES
    elif SCENARIO_TABLES & (objects["table"] | objects["view"]):
        return False
    if not required.issubset(objects["table"]) or not ARTIFACT_VIEWS.keys() <= objects["view"]:
        return False
    if not {"key", "value"}.issubset({row[1] for row in conn.execute("PRAGMA table_info(metadata)")}):
        return False
    identities = dict(conn.execute(
        "SELECT key,value FROM metadata WHERE key IN ('artifact_store_uuid','artifact_generation')"))
    return all(valid_uuid(identities.get(key)) for key in ("artifact_store_uuid", "artifact_generation"))


def is_artifact_draft(conn):
    """Distinguish the published tracker schema 4 from the pre-release artifact layout."""
    return conn.execute("PRAGMA user_version").fetchone()[0] == 4 and has_artifact_layout(conn, 4)


def artifact_task_source(conn):
    """Choose the projection once per traversal, including before an explicit migration."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if 6 <= version <= MIGRATION_TARGET or (version == 4 and is_artifact_draft(conn)):
        return task_table(version >= 7)
    return None


def has_artifacts(conn):
    return artifact_task_source(conn) is not None


@lru_cache(maxsize=2)
def active_tasks_sql(*, by_task=False):
    """The stored view and task-index lookups evaluate the same correction rule."""
    template = Path(__file__).with_name("artifact_active_tasks.sql").read_text(encoding="utf-8")
    return template.format(index_hint=" INDEXED BY artifact_tasks_by_task" if by_task else "")


def task_table(active):
    return "artifact_active_tasks" if active else "artifact_tasks"


def by_task(filters):
    # INDEXED BY applies only to a base table. Put it inside the active view's
    # SELECT so an early ANALYZE cannot turn exact task lookups into full scans.
    if filters["tasks"] == "artifact_tasks":
        return "artifact_tasks t INDEXED BY artifact_tasks_by_task"
    return "(" + active_tasks_sql(by_task=True) + ") t"


def filters_for(args, project):
    general = getattr(args, "general", False)
    if general and (not project or args.task is not None or args.role is not None):
        raise ArtifactError("invalid_reference", "--general requires a project and cannot be combined with --task or --role")
    if args.role and not args.task:
        raise ArtifactError("invalid_reference", "--role requires --task")

    # Keep the original cursor scope for clients continuing an existing list.
    filters = dict(project=project, task=args.task, role=args.role, kind=args.type,
                   id=getattr(args, "id", None), all=getattr(args, "all_versions", False))
    if general:
        filters["general"] = True
    tag = getattr(args, "tag", None)
    if tag is not None:
        filters["tag"] = tag
    return filters


def task_conditions(filters):
    conditions = ["t.task_id=:task"]
    if filters["project"] is not None:
        conditions.append("t.project_id=:project")
    if filters["role"] is not None:
        conditions.append("t.role=:role")
    if filters["id"] is not None:
        conditions.append("t.entity_id='artifact:'||:id")
    return " AND ".join(conditions)


def version_membership(filters):
    if filters.get("general"):
        # A used-only version stays in General. Ordering the non-null producer
        # IDs lets SQLite seek this version's facts even with stale statistics.
        return f""" AND (SELECT t.task_id FROM {filters['tasks']} t
                  WHERE t.entity_id=v.entity_id AND t.version_uid=v.version_uid
                    AND t.project_id=:project AND t.role='produced'
                  ORDER BY t.task_id LIMIT 1) IS NULL"""
    if filters["task"] is None:
        return ""
    # Collect matching task facts once. A correlated scan per candidate version
    # would repeatedly walk the same task's history for every sibling card.
    return f" AND v.version_uid IN (SELECT t.version_uid FROM {filters['tasks']} t WHERE " + task_conditions(filters) + ")"


TASK_PROJECTS = "SELECT ep.project_id FROM entry_projects ep WHERE likelihood(ep.entry_id=:task,0.0001)"


def shared_task_projects(card):
    # A task has at most 100 project memberships. Probe each membership by
    # the card/project key so unrelated entries and imports cannot multiply.
    return TASK_PROJECTS + f""" AND EXISTS (SELECT 1 FROM artifact_projects ap
               WHERE likelihood(ap.entity_id={card},0.0001) AND likelihood(ap.project_id=ep.project_id,0.0001))"""


def role_columns(filters):
    if filters["task"] is None:
        return "0 AS produced,0 AS used"
    facts = f"{filters['tasks']} t"
    conditions = "unlikely(t.entity_id=v.entity_id) AND unlikely(t.version_uid=v.version_uid) AND t.task_id=:task"
    if filters["project"] is None and filters["role"] is not None:
        # The task may participate in several projects. Only show its other role
        # if one project contains both facts. The unique membership key allows
        # at most two rows per version, task and project, including after correction.
        both = f"""EXISTS ({shared_task_projects('v.entity_id')} AND (SELECT count(*) FROM {facts}
                   WHERE {conditions} AND t.project_id=ep.project_id)=2)"""
        if filters["role"] == "used":
            return f"{both} AS produced,1 AS used"
        return f"1 AS produced,{both} AS used"
    if filters["project"] is not None:
        facts = by_task(filters)
        conditions += " AND t.project_id=:project"
    else:
        # Probe each task project with the complete task/project/role/card/UID
        # key. The fact's foreign keys already require the card in that project.
        facts = "entry_projects ep CROSS JOIN " + by_task(filters)
        conditions += " AND likelihood(ep.entry_id=:task,0.0001) AND t.project_id=ep.project_id"
    # The version selection already established the requested role. Only the
    # other role needs a lookup within those same participating projects.
    return ", ".join(
        f"1 AS {role}" if filters["role"] == role else
        f"EXISTS (SELECT 1 FROM {facts} WHERE {conditions} AND t.role='{role}') AS {role}"
        for role in ("produced", "used")
    )


def matching_project(filters):
    if filters["project"] is not None:
        return ":project"
    if filters["task"] is None:
        return "v.project_id"
    # A task can use an imported card in a different project from publication.
    # Without a project selector, attribute its result only when unambiguous.
    return f"""(SELECT CASE WHEN min(t.project_id)=max(t.project_id) THEN min(t.project_id) END
               FROM {filters['tasks']} t WHERE unlikely(t.entity_id=v.entity_id) AND unlikely(t.version_uid=v.version_uid)
               AND t.task_id=:task AND t.project_id IN ({shared_task_projects('v.entity_id')})
               AND (:role IS NULL OR t.role=:role))"""


def metadata_conditions(filters):
    predicate = ""
    if filters["kind"] is not None:
        predicate += " AND c.artifact_type=:kind"
    if "tag" in filters:
        predicate += " AND EXISTS(SELECT 1 FROM json_each(e.tags) tag WHERE tag.value=:tag)"
    return predicate


def count_task_facts(filters):
    source = by_task(filters)
    scope = task_conditions(filters)
    if filters["id"] is not None:
        # Seek the full task/project/role/card key for each eligible pair.
        # With IN predicates SQLite can stop the index prefix at the project
        # and visit every sibling version even after a fresh ANALYZE.
        if filters["project"] is None:
            source = f"({TASK_PROJECTS}) p CROSS JOIN {source}"
            scope += " AND t.project_id=p.project_id"
        if filters["role"] is None:
            source = f"(SELECT 'produced' AS role UNION ALL SELECT 'used') r CROSS JOIN {source}"
            scope += " AND t.role=r.role"
    return source, scope


def count_sql(filters):
    # Start with the narrowest membership. Project links include imported cards,
    # and task facts already carry the exact project and version of participation.
    if filters["task"] is not None:
        # A version may have several roles or participate in multiple projects.
        # Group the selected facts before checking a card's tags. With stale
        # statistics SQLite may otherwise scan all versions for each exact UID.
        matches = "count(DISTINCT t.version_uid)" if filters["all"] else "1"
        source, scope = count_task_facts(filters)
        tables = f"""(SELECT t.entity_id,{matches} AS matches FROM {source}
                     WHERE {scope} AND (SELECT v.closed FROM artifact_versions v
                     WHERE unlikely(v.version_uid=t.version_uid))=1 GROUP BY t.entity_id) m"""
        card, predicate = "m.entity_id", "1"
        aggregate = "coalesce(sum(m.matches),0)"
    elif filters["project"] is not None and filters["id"] is None:
        tables, card, predicate = "artifact_projects p", "p.entity_id", "p.project_id=:project"
    else:
        tables, card, predicate = "artifact_catalog c", "c.entity_id", "1"
        if filters["id"] is not None:
            predicate += " AND c.entity_id='artifact:'||:id"
        if filters["project"] is not None:
            predicate += """ AND EXISTS(SELECT 1 FROM artifact_projects p
                            WHERE p.entity_id=c.entity_id AND p.project_id=:project)"""

    # Check metadata once per candidate card.
    if filters["kind"] is not None and card != "c.entity_id":
        tables += f" CROSS JOIN artifact_catalog c ON unlikely(c.entity_id={card})"
    if "tag" in filters:
        tables += f" CROSS JOIN entities e ON unlikely(e.id={card})"
    predicate += metadata_conditions(filters)

    if filters["task"] is None:
        # STAT4 can favor a full scan for a skewed history. The correlated
        # lookup needs just one card, even when a sibling owns most versions.
        history = f"FROM artifact_versions v WHERE unlikely(v.entity_id={card}) AND v.closed=1"
        history += version_membership(filters)
        # A scalar aggregate is evaluated only for cards passing metadata filters.
        # A join can run json_each(tags) once per version even with a fixed join order.
        if filters["all"]:
            aggregate = f"coalesce(sum((SELECT count(*) {history})),0)"
        else:
            aggregate = f"coalesce(sum(EXISTS(SELECT 1 {history})),0)"
    return f"SELECT {aggregate} FROM {tables} WHERE {predicate}", filters


def card_task_conditions(filters, card):
    if filters["project"] is not None:
        project = "=:project"
    else:
        project = f"IN ({shared_task_projects(card)})"
    role = "=:role" if filters["role"] is not None else "IN ('produced','used')"
    return f"t.task_id=:task AND t.project_id {project} AND t.role {role} AND t.entity_id={card}"


def latest_query(filters, *, one_card=False, include_roles=True):
    # A list page supplies one participating card at a time. Suggestions rank
    # all participating cards in a single query. Both choose exactly the same UID.
    if one_card:
        members, card, predicate = "artifact_catalog c", "c.entity_id", "c.entity_id=:card"
    elif filters["task"] is not None:
        scope = task_conditions(filters)
        members = f"""(SELECT DISTINCT t.entity_id FROM {by_task(filters)}
                       WHERE {scope} AND t.entity_id>:entity_after) m"""
        card, predicate = "m.entity_id", "1"
    elif filters["project"] is not None:
        members, card = "artifact_projects p", "p.entity_id"
        predicate = "p.project_id=:project AND p.entity_id>:entity_after"
    else:
        members, card, predicate = "artifact_catalog c", "c.entity_id", "c.entity_id>:entity_after"
    if filters["id"] is not None:
        predicate += f" AND {card}='artifact:'||:id"
    history = f"SELECT v.version_uid FROM artifact_versions v WHERE unlikely(v.entity_id={card}) AND v.closed=1"
    if filters["task"] is None:
        matching = history + version_membership(filters) + " ORDER BY v.version DESC LIMIT 1"
    else:
        # Stop at the head for a dense task. If it did not participate, look
        # up the task's exact versions, even when only v1 of a long history matches.
        facts = card_task_conditions(filters, card)
        head = history + " ORDER BY v.version DESC LIMIT 1"
        head_fact = f"""SELECT t.version_uid FROM {by_task(filters)}
                        WHERE {facts} AND t.version_uid=({head}) LIMIT 1"""
        exact = f"""SELECT x.version_uid FROM {by_task(filters)}
                    CROSS JOIN artifact_versions x ON likelihood(x.version_uid=t.version_uid,0.0001)
                    WHERE {facts} AND x.closed=1 ORDER BY x.version DESC LIMIT 1"""
        matching = f"SELECT coalesce(({head_fact}),({exact}))"
    if card != "c.entity_id":
        members += f" CROSS JOIN artifact_catalog c ON unlikely(c.entity_id={card})"
    # The entity ID is unique. SQLite 3.43 can otherwise build an automatic
    # index over the whole workspace before returning even a one-card page.
    tables = f"""{members} CROSS JOIN entities e ON likelihood(e.id={card},0.0001)
                  CROSS JOIN artifact_versions v ON unlikely(v.version_uid=({matching}))"""
    if not one_card:
        predicate += metadata_conditions(filters)
    return catalog_query(filters, tables, predicate, card, include_roles=include_roles)


def selection_sql(filters, after=None, *, tasks, tag_budget=512, count=False, include_roles=True):
    """Select the latest matching version per card or full history, optionally counting the matches."""
    filters = dict(filters, tasks=tasks)
    if count:
        return count_sql(filters)
    params = dict(filters, tag_budget=tag_budget, entity_after=after["entity_id"] if after else "",
                  version_after=after["version"] if after else 0)
    if not filters["all"]:
        return latest_query(filters, include_roles=include_roles), params
    participation = version_membership(filters)
    tables = "artifact_versions v JOIN artifact_catalog c USING(entity_id)"
    order = "v.entity_id,v.version"
    predicate = "v.closed=1 AND (v.entity_id,v.version)>(:entity_after,:version_after)" + participation
    if filters["id"] is not None:
        predicate += " AND c.entity_id='artifact:'||:id"
    if filters["project"] is not None:
        predicate += """ AND EXISTS(SELECT 1 FROM artifact_projects p
                        WHERE p.entity_id=c.entity_id AND p.project_id=:project)"""
    predicate += metadata_conditions(filters)
    tables += " JOIN entities e ON e.id=c.entity_id"
    return catalog_query(filters, tables, predicate, order, include_roles=include_roles), params


def catalog_query(filters, tables, predicate, order, *, include_roles=True):
    roles = role_columns(filters) + "," if include_roles else ""
    return f"""SELECT v.entity_id,v.version_uid,v.version,v.project_id AS publication_project,
              {matching_project(filters)} AS project_id,
              substr(e.title,1,512) AS title,length(e.title)>512 AS long_title,c.artifact_type,
              CASE WHEN length(e.tags)<=:tag_budget THEN e.tags END AS tags,e.updated_at,{roles}
              (SELECT version_uid FROM artifact_versions h WHERE unlikely(h.entity_id=c.entity_id) AND h.closed=1
               ORDER BY version DESC LIMIT 1) AS head
              FROM {tables} WHERE {predicate} ORDER BY {order}"""


def task_cards(conn, filters, entity_after, *, inclusive):
    # Each project/role pair is ordered by card. Seek past a card's entire
    # run of facts, even if a rejected card owns thousands of versions.
    sql = f"""SELECT t.entity_id FROM {by_task(filters)}
             WHERE t.task_id=:task AND t.project_id=:project AND t.role=:role"""
    if filters["id"] is not None:
        sql += " AND t.entity_id='artifact:'||:id"

    filtered = filters["kind"] is not None or "tag" in filters

    def cards_in_scope(project, role):
        params = dict(filters, project=project, role=role, last=entity_after, batch=4 if filtered else 1)
        comparison = ">=" if inclusive else ">"
        while True:
            first = f"{sql} AND t.entity_id{comparison}:last ORDER BY t.entity_id LIMIT 1"
            query = first
            if filtered:
                # Seek to distinct card IDs, including when a single card has
                # thousands of task facts. Sort only this bounded batch.
                successor = f"{sql} AND t.entity_id>cards.id ORDER BY t.entity_id LIMIT 1"
                query = f"""WITH RECURSIVE cards(id) AS (
                            SELECT ({first}) UNION ALL SELECT ({successor}) FROM cards
                            WHERE cards.id IS NOT NULL LIMIT :batch)
                            SELECT id FROM cards WHERE id IS NOT NULL ORDER BY id"""
            rows = conn.execute(query, params).fetchall()
            yield from (row[0] for row in rows)
            if len(rows) < params["batch"]:
                return
            params["last"], comparison = rows[-1][0], ">"
            if filtered:
                params["batch"] = min(128, 2 * params["batch"])

    projects = (filters["project"],)
    if filters["project"] is None:
        projects = (p for p, in conn.execute(TASK_PROJECTS, filters))
    roles = (filters["role"],) if filters["role"] is not None else ("produced", "used")
    scopes = (cards_in_scope(project, role) for project in projects for role in roles)
    cards = (card for card, _ in groupby(merge(*scopes)))
    if filtered:
        yield from filter_task_cards(conn, filters, cards)
    else:
        yield from cards


def filter_task_cards(conn, filters, cards):
    # A card can participate in several projects and roles. Check its shared
    # metadata after merging those streams, before opening any version history.
    tables = "batch b CROSS JOIN artifact_catalog c ON unlikely(c.entity_id=b.id)"
    if "tag" in filters:
        tables += " CROSS JOIN entities e ON unlikely(e.id=b.id)"
    predicate = metadata_conditions(filters)
    size = 4
    while group := list(islice(cards, size)):
        keys = {f"card{i}": card for i, card in enumerate(group)}
        values = ",".join(f"(:{key})" for key in keys)
        query = f"WITH batch(id) AS (VALUES {values}) SELECT b.id FROM {tables} WHERE 1 {predicate} ORDER BY b.id"
        yield from (row[0] for row in conn.execute(query, {**filters, **keys}))
        size = min(128, 2 * size)


VERSION_METADATA = """ CROSS JOIN artifact_catalog c ON unlikely(c.entity_id=v.entity_id)
                       CROSS JOIN entities e ON unlikely(e.id=v.entity_id)"""


def task_history(conn, filters, after, *, tag_budget):
    # Card membership and metadata have already been checked by task_cards.
    maximum = "SELECT max(version) FROM artifact_versions WHERE entity_id=:card"
    facts = f"FROM {by_task(filters)} WHERE " + card_task_conditions(filters, ":card")
    exact = f"""(SELECT DISTINCT t.version_uid {facts}) u CROSS JOIN artifact_versions v
                ON unlikely(v.version_uid=u.version_uid)"""
    eligible = "v.closed=1 AND v.version>:lower"
    exact_sql = f"SELECT v.version_uid FROM {exact} WHERE {eligible} ORDER BY v.version"
    membership = f" AND EXISTS (SELECT 1 {facts} AND t.version_uid=v.version_uid)"
    window_sql = f"""SELECT v.version_uid FROM artifact_versions v WHERE {eligible}
                     AND unlikely(v.entity_id=:card) AND v.version<=:upper {membership} ORDER BY v.version"""
    # Sort only immutable version keys. Long shared tags and per-version roles
    # are projected lazily for the rows the page actually consumes. The UID
    # is unique even when the last ANALYZE saw a single version.
    detail = catalog_query(filters, "artifact_versions v" + VERSION_METADATA,
                           "likelihood(v.version_uid=:uid,0.0001)", "v.version")
    entity_after = after["entity_id"] if after else ""
    for card in task_cards(conn, filters, entity_after, inclusive=True):
        params = dict(filters, card=card, tag_budget=tag_budget)
        last_version = conn.execute(maximum, params).fetchone()[0]
        lower = after["version"] if card == entity_after else 0
        # Facts are ordered by UUID, history by version number. Stream a short
        # chronological window while there are more facts than versions to
        # probe. Doubling bounds the total probing before a sparse task can
        # switch to its exact UIDs, including on the last page after an old v1.
        # Keep the sample cursor open as the windows grow. Restarting it for
        # each window would recheck the correction journal for the same facts.
        sample = conn.execute(f"SELECT 1 {facts}", params)
        sampled = 0
        width = 8
        while lower < last_version:
            upper = min(last_version, lower + width)
            params.update(lower=lower, upper=upper)
            needed = upper - lower + 1
            if sampled < needed:
                sampled += sum(1 for _ in islice(sample, needed - sampled))
            sparse = sampled < needed
            for uid, in conn.execute(exact_sql if sparse else window_sql, params):
                yield from conn.execute(detail, dict(params, uid=uid))
            if sparse:
                break
            lower = upper
            width *= 2


def listing_rows(conn, filters, after, *, tasks, tag_budget):
    filters = dict(filters, tasks=tasks)
    if not filters["all"] and filters["task"] is not None:
        # A join to ordered task facts can sort all cards before the first row.
        entity_after = after["entity_id"] if after else ""
        params = dict(filters, tag_budget=tag_budget)
        sql = latest_query(filters, one_card=True)
        for card in task_cards(conn, filters, entity_after, inclusive=False):
            yield from conn.execute(sql, dict(params, card=card))
        return
    if filters["all"] and filters["task"] is not None:
        yield from task_history(conn, filters, after, tag_budget=tag_budget)
        return
    if not filters["all"] or not (filters.get("general") or "tag" in filters):
        sql, params = selection_sql(filters, after, tasks=tasks, tag_budget=tag_budget)
        yield from conn.execute(sql, params)
        return

    # Check metadata once per candidate card, then stream its ordered history.
    # A single join can also sort a whole card before yielding the first row.
    params = dict(filters, tag_budget=tag_budget, entity_after=after["entity_id"] if after else "")
    if filters["project"] is not None:
        members, card = "artifact_projects p", "p.entity_id"
        if filters["kind"] is not None:
            members += " CROSS JOIN artifact_catalog c ON unlikely(c.entity_id=p.entity_id)"
    else:
        members, card = "artifact_catalog c", "c.entity_id"
    if "tag" in filters:
        members += f" CROSS JOIN entities e ON unlikely(e.id={card})"
    members = f"SELECT {card} FROM {members} WHERE {card}>=:entity_after" + metadata_conditions(filters)
    if filters["project"] is not None:
        members += " AND p.project_id=:project"
    if filters["id"] is not None:
        members += f" AND {card}='artifact:'||:id"
    # Each version has exactly one catalog row and one entity. A workspace
    # last analyzed with a single card can otherwise scan both tables per row.
    tables = "artifact_versions v" + VERSION_METADATA
    predicate = "v.entity_id=:card AND v.version>:lower AND v.closed=1" + version_membership(filters)
    sql = catalog_query(filters, tables, predicate, "v.version")
    for (entity_id,) in conn.execute(members + f" ORDER BY {card}", params):
        lower = after["version"] if after is not None and entity_id == after["entity_id"] else 0
        yield from conn.execute(sql, dict(params, card=entity_id, lower=lower))
