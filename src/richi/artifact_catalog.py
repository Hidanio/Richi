"""Metadata selection shared by catalog pages and search suggestions."""

from heapq import merge
from itertools import groupby, islice

from .errors import ArtifactError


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
        return """ AND (SELECT t.task_id FROM artifact_tasks t
                  WHERE t.entity_id=v.entity_id AND t.version_uid=v.version_uid
                    AND t.project_id=:project AND t.role='produced'
                  ORDER BY t.task_id LIMIT 1) IS NULL"""
    if filters["task"] is None:
        return ""
    # Collect matching task facts once. A correlated scan per candidate version
    # would repeatedly walk the same task's history for every sibling card.
    return " AND v.version_uid IN (SELECT t.version_uid FROM artifact_tasks t WHERE " + task_conditions(filters) + ")"


TASK_PROJECTS = "SELECT ep.project_id FROM entry_projects ep WHERE likelihood(ep.entry_id=:task,0.0001)"


def shared_task_projects(card):
    # A task has at most 100 project memberships. Probe each membership by
    # the card/project key so unrelated entries and imports cannot multiply.
    return TASK_PROJECTS + f""" AND EXISTS (SELECT 1 FROM artifact_projects ap
               WHERE likelihood(ap.entity_id={card},0.0001) AND likelihood(ap.project_id=ep.project_id,0.0001))"""


def role_columns(filters):
    if filters["task"] is None:
        return "0 AS produced,0 AS used"
    facts = "artifact_tasks t"
    conditions = "unlikely(t.entity_id=v.entity_id) AND unlikely(t.version_uid=v.version_uid) AND t.task_id=:task"
    if filters["project"] is not None:
        # This index fixes all five keys for each role even if the last
        # analysis saw only one fact in the entire task table.
        facts += " INDEXED BY artifact_tasks_by_task"
        conditions += " AND t.project_id=:project"
    else:
        conditions += f" AND t.project_id IN ({shared_task_projects('v.entity_id')})"
    if filters["project"] is None and filters["role"] is not None:
        # A role selects participating projects. Show every role the task has
        # in those projects for this version, including a second local role.
        facts += " JOIN artifact_tasks m USING(entity_id,version_uid,project_id,task_id)"
        conditions += " AND m.role=:role"
    return ", ".join(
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
               FROM artifact_tasks t WHERE unlikely(t.entity_id=v.entity_id) AND unlikely(t.version_uid=v.version_uid)
               AND t.task_id=:task AND t.project_id IN ({shared_task_projects('v.entity_id')})
               AND (:role IS NULL OR t.role=:role))"""


def metadata_conditions(filters):
    predicate = ""
    if filters["kind"] is not None:
        predicate += " AND c.artifact_type=:kind"
    if "tag" in filters:
        predicate += " AND EXISTS(SELECT 1 FROM json_each(e.tags) tag WHERE tag.value=:tag)"
    return predicate


def count_sql(filters):
    # Start with the narrowest membership. Project links include imported cards,
    # and task facts already carry the exact project and version of participation.
    if filters["task"] is not None:
        # A version may have several roles or participate in multiple projects.
        # Group the selected facts before checking a card's tags. With stale
        # statistics SQLite may otherwise scan all versions for each exact UID.
        matches = "count(DISTINCT t.version_uid)" if filters["all"] else "1"
        tables = f"""(SELECT t.entity_id,{matches} AS matches FROM artifact_tasks t
                     WHERE {task_conditions(filters)} AND (SELECT v.closed FROM artifact_versions v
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


def latest_query(filters, *, one_card=False):
    # A list page supplies one participating card at a time. Suggestions rank
    # all participating cards in a single query. Both choose exactly the same UID.
    if one_card:
        members, card, predicate = "artifact_catalog c", "c.entity_id", "c.entity_id=:card"
    elif filters["task"] is not None:
        scope = task_conditions(filters)
        members = f"""(SELECT DISTINCT t.entity_id FROM artifact_tasks t INDEXED BY artifact_tasks_by_task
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
        head_fact = f"""SELECT t.version_uid FROM artifact_tasks t INDEXED BY artifact_tasks_by_task
                        WHERE {facts} AND t.version_uid=({head}) LIMIT 1"""
        exact = f"""SELECT x.version_uid FROM artifact_tasks t INDEXED BY artifact_tasks_by_task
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
    return catalog_query(filters, tables, predicate, card)


def selection_sql(filters, after=None, *, tag_budget=512, count=False):
    """Select the latest matching version per card or full history, optionally counting the matches."""
    if count:
        return count_sql(filters)
    params = dict(filters, tag_budget=tag_budget, entity_after=after["entity_id"] if after else "",
                  version_after=after["version"] if after else 0)
    if not filters["all"]:
        return latest_query(filters), params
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
    return catalog_query(filters, tables, predicate, order), params


def catalog_query(filters, tables, predicate, order):
    return f"""SELECT v.entity_id,v.version_uid,v.version,v.project_id AS publication_project,
              {matching_project(filters)} AS project_id,
              substr(e.title,1,512) AS title,length(e.title)>512 AS long_title,c.artifact_type,
              CASE WHEN length(e.tags)<=:tag_budget THEN e.tags END AS tags,e.updated_at,{role_columns(filters)},
              (SELECT version_uid FROM artifact_versions h WHERE unlikely(h.entity_id=c.entity_id) AND h.closed=1
               ORDER BY version DESC LIMIT 1) AS head
              FROM {tables} WHERE {predicate} ORDER BY {order}"""


def task_cards(conn, filters, entity_after, *, inclusive):
    # Each project/role pair is ordered by card. Seek past a card's entire
    # run of facts, even if a rejected card owns thousands of versions.
    sql = """SELECT t.entity_id FROM artifact_tasks t INDEXED BY artifact_tasks_by_task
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
    facts = "FROM artifact_tasks t INDEXED BY artifact_tasks_by_task WHERE " + card_task_conditions(filters, ":card")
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
        width = 8
        while lower < last_version:
            upper = min(last_version, lower + width)
            params.update(lower=lower, upper=upper, width=upper - lower)
            sparse = conn.execute(f"SELECT 1 {facts} LIMIT 1 OFFSET :width", params).fetchone() is None
            for uid, in conn.execute(exact_sql if sparse else window_sql, params):
                yield from conn.execute(detail, dict(params, uid=uid))
            if sparse:
                break
            lower = upper
            width *= 2


def listing_rows(conn, filters, after, *, tag_budget):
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
        sql, params = selection_sql(filters, after, tag_budget=tag_budget)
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
