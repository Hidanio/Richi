"""Metadata selection shared by catalog pages and search suggestions."""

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


def role_columns(filters):
    if filters["task"] is None:
        return "0 AS produced,0 AS used"
    facts = "artifact_tasks t"
    conditions = "t.entity_id=v.entity_id AND t.version_uid=v.version_uid AND t.task_id=:task"
    if filters["project"] is not None:
        conditions += " AND t.project_id=:project"
    elif filters["role"] is not None:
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
    return """(SELECT CASE WHEN min(t.project_id)=max(t.project_id) THEN min(t.project_id) END
               FROM artifact_tasks t WHERE t.entity_id=v.entity_id AND t.version_uid=v.version_uid
               AND t.task_id=:task AND (:role IS NULL OR t.role=:role))"""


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


def selection_sql(filters, after=None, *, tag_budget=512, count=False):
    """Select the latest matching version per card or full history, optionally counting the matches."""
    if count:
        return count_sql(filters)
    participation = version_membership(filters)
    params = dict(filters, tag_budget=tag_budget, entity_after=after["entity_id"] if after else "",
                  version_after=after["version"] if after else 0)
    if filters.get("general") and not filters["all"]:
        # Walk project membership in page order. For each card, stop at the
        # first eligible version, then fetch its metadata by that unique UID.
        # Tiny pre-growth planner statistics can otherwise favor scanning v
        # and repeating the descending search for every historical version.
        matching = """SELECT v.version_uid FROM artifact_versions v WHERE v.entity_id=p.entity_id
                      AND v.closed=1""" + participation + " ORDER BY v.version DESC LIMIT 1"
        tables = f"""artifact_projects p CROSS JOIN artifact_catalog c ON unlikely(c.entity_id=p.entity_id)
                     CROSS JOIN entities e ON unlikely(e.id=p.entity_id)
                     CROSS JOIN artifact_versions v ON unlikely(v.version_uid=({matching}))"""
        predicate = "p.project_id=:project AND p.entity_id>:entity_after" + metadata_conditions(filters)
        if filters["id"] is not None:
            predicate += " AND p.entity_id='artifact:'||:id"
        return catalog_query(filters, tables, predicate, "p.entity_id"), params
    if filters["all"]:
        tables = "artifact_versions v JOIN artifact_catalog c USING(entity_id)"
        order = "v.entity_id,v.version"
        predicate = "v.closed=1 AND (v.entity_id,v.version)>(:entity_after,:version_after)" + participation
    else:
        tables = "artifact_catalog c JOIN artifact_versions v USING(entity_id)"
        order = "c.entity_id"
        if filters["project"] is not None:
            # Seek through the selected project's memberships. A workspace can
            # have many unrelated cards sorted between two visible results.
            tables += " JOIN artifact_projects p ON p.entity_id=c.entity_id AND p.project_id=:project"
            order = "p.entity_id"
        matching = """SELECT v.version_uid FROM artifact_versions v
                      WHERE v.entity_id=c.entity_id AND v.closed=1""" + participation
        predicate = f"""v.closed=1 AND {order}>:entity_after
                        AND v.version_uid=({matching} ORDER BY v.version DESC LIMIT 1)"""
    if filters["id"] is not None:
        predicate += " AND c.entity_id='artifact:'||:id"
    if filters["all"] and filters["project"] is not None:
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
              (SELECT version_uid FROM artifact_versions h WHERE h.entity_id=c.entity_id AND h.closed=1
               ORDER BY version DESC LIMIT 1) AS head
              FROM {tables} WHERE {predicate} ORDER BY {order}"""


def listing_rows(conn, filters, after, *, tag_budget):
    tagged_cards = "tag" in filters and filters["task"] is None
    if not filters["all"] or not (filters.get("general") or tagged_cards):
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
    tables = """artifact_versions v CROSS JOIN artifact_catalog c ON unlikely(c.entity_id=v.entity_id)
                CROSS JOIN entities e ON unlikely(e.id=v.entity_id)"""
    predicate = "v.entity_id=:card AND v.version>:lower AND v.closed=1" + version_membership(filters)
    sql = catalog_query(filters, tables, predicate, "v.version")
    for (entity_id,) in conn.execute(members + f" ORDER BY {card}", params):
        lower = after["version"] if after is not None and entity_id == after["entity_id"] else 0
        yield from conn.execute(sql, dict(params, card=entity_id, lower=lower))
