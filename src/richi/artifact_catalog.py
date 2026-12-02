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


def version_membership(filters):
    if filters.get("general"):
        # A later use of project-wide material does not remove it from General.
        return """ AND NOT EXISTS (SELECT 1 FROM artifact_tasks t
                  WHERE t.entity_id=v.entity_id AND t.version_uid=v.version_uid
                    AND t.project_id=:project AND t.role='produced')"""
    if filters["task"] is None:
        return ""
    # Collect matching task facts once. A correlated scan per candidate version
    # would repeatedly walk the same task's history for every sibling card.
    conditions = ["t.task_id=:task"]
    if filters["project"] is not None:
        conditions.append("t.project_id=:project")
    if filters["role"] is not None:
        conditions.append("t.role=:role")
    if filters["id"] is not None:
        conditions.append("t.entity_id='artifact:'||:id")
    return " AND v.version_uid IN (SELECT t.version_uid FROM artifact_tasks t WHERE " + " AND ".join(conditions) + ")"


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


def selection_sql(filters, after=None, *, tag_budget=512, count=False):
    """Select the latest matching version per card or full history, optionally counting the matches."""
    participation = version_membership(filters)
    if (count and filters["all"] and filters["project"] is not None and after is None
            and all(filters[key] is None for key in ("task", "id", "kind")) and "tag" not in filters):
        # CROSS JOIN starts with the project's member cards, including imported
        # ones. Selective filters below keep their own index choices.
        sql = """SELECT count(*) FROM artifact_projects p
                 CROSS JOIN artifact_versions v ON v.entity_id=p.entity_id
                 WHERE p.project_id=:project AND v.closed=1"""
        return sql + participation, filters

    if filters["all"]:
        tables = "artifact_versions v JOIN artifact_catalog c USING(entity_id)"
        order = "v.entity_id,v.version"
        predicate = "v.closed=1 AND (v.entity_id,v.version)>(:entity_after,:version_after)" + participation
    else:
        tables = "artifact_catalog c"
        if not count:
            tables += " JOIN artifact_versions v USING(entity_id)"
        order = "c.entity_id"
        if filters["project"] is not None:
            # Seek through the selected project's memberships. A workspace can
            # have many unrelated cards sorted between two visible results.
            tables += " JOIN artifact_projects p ON p.entity_id=c.entity_id AND p.project_id=:project"
            order = "p.entity_id"
        matching = """SELECT v.version_uid FROM artifact_versions v
                      WHERE v.entity_id=c.entity_id AND v.closed=1""" + participation
        if count:
            predicate = f"{order}>:entity_after AND EXISTS ({matching})"
        else:
            predicate = f"""v.closed=1 AND {order}>:entity_after
                            AND v.version_uid=({matching} ORDER BY v.version DESC LIMIT 1)"""
    if filters["id"] is not None:
        predicate += " AND c.entity_id='artifact:'||:id"
    if filters["kind"] is not None:
        predicate += " AND c.artifact_type=:kind"
    if filters["all"] and filters["project"] is not None:
        predicate += """ AND EXISTS(SELECT 1 FROM artifact_projects p
                        WHERE p.entity_id=c.entity_id AND p.project_id=:project)"""
    if "tag" in filters:
        predicate += " AND EXISTS(SELECT 1 FROM json_each(e.tags) tag WHERE tag.value=:tag)"

    if not count or "tag" in filters:
        tables += " JOIN entities e ON e.id=c.entity_id"
    if count:
        sql = f"SELECT count(*) FROM {tables} WHERE {predicate}"
    else:
        sql = f"""SELECT v.entity_id,v.version_uid,v.version,v.project_id AS publication_project,
              {matching_project(filters)} AS project_id,
              substr(e.title,1,512) AS title,length(e.title)>512 AS long_title,c.artifact_type,
              CASE WHEN length(e.tags)<=:tag_budget THEN e.tags END AS tags,e.updated_at,{role_columns(filters)},
              (SELECT version_uid FROM artifact_versions h WHERE h.entity_id=c.entity_id AND h.closed=1
               ORDER BY version DESC LIMIT 1) AS head
              FROM {tables} WHERE {predicate} ORDER BY {order}"""
    params = dict(filters, tag_budget=tag_budget, entity_after=after["entity_id"] if after else "",
                  version_after=after["version"] if after else 0)
    return sql, params
