WITH facts AS (
    SELECT 'entity:' || p.entity_id AS a, 'project:' || p.project_id AS p,
           NULL AS t, NULL AS role, p.project_id, e.knowledge_state
    FROM artifact_projects p JOIN entities e ON e.id=p.entity_id
    WHERE {memberships}
    UNION ALL
    SELECT DISTINCT 'entity:' || f.entity_id, 'project:' || f.project_id,
           'entry:' || f.task_id, f.role, f.project_id, e.knowledge_state
    FROM artifact_tasks f JOIN entities e ON e.id=f.entity_id
    WHERE {tasks}
), keys AS (
    SELECT *, length(a)||':'||a AS ka, length(p)||':'||p AS kp,
              length(t)||':'||t AS kt, length(role)||':'||role AS kr FROM facts
)
SELECT CASE WHEN t IS NULL THEN 'artifact-project:'||ka||kp
            ELSE 'artifact-task:'||kt||ka||kp||kr END AS id,
       coalesce(t,a) AS from_ref, CASE WHEN t IS NULL THEN p ELSE a END AS to_ref,
       CASE WHEN t IS NULL THEN 'belongs_to_project' ELSE role||'_artifact' END AS kind,
       knowledge_state, CASE WHEN t IS NULL THEN 'artifact_project' ELSE 'artifact_task' END AS origin,
       project_id FROM keys
