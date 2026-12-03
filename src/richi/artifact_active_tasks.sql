SELECT * FROM (
    SELECT t.*, t.rowid AS membership_id, CASE WHEN t.role='used' THEN coalesce((
        SELECT max(e.revision) FROM artifact_task_events e
        WHERE e.entity_id=t.entity_id AND e.version_uid=t.version_uid AND e.project_id=t.project_id
              AND e.task_id=t.task_id AND e.role=t.role
    ),0) END AS revision
    FROM artifact_tasks t{index_hint}
) WHERE role='produced' OR revision % 2=0
