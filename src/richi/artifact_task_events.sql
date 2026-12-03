CREATE TABLE artifact_task_events (
    entity_id TEXT NOT NULL,
    version_uid TEXT NOT NULL,
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role='used'),
    revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0),
    state TEXT NOT NULL CHECK(state=CASE revision % 2 WHEN 1 THEN 'revoked' ELSE 'reinstated' END),
    reason TEXT NOT NULL CHECK(
        typeof(reason)='text' AND length(reason) BETWEEN 1 AND 300
        AND reason=trim(reason, char(32,160,5760,8192,8193,8194,8195,8196,8197,8198,
                                    8199,8200,8201,8202,8232,8233,8239,8287,12288))
        AND instr(reason,char(0))=0
        AND reason NOT GLOB ('*[' || char(1) || '-' || char(31) || char(127) || '-' || char(159) || ']*')
    ),
    at TEXT NOT NULL CHECK(
        typeof(at)='text' AND instr(at,char(0))=0 AND substr(at,11,1)='T' AND substr(at,-1)='Z'
        AND (length(at)=20 OR (length(at)=27 AND substr(at,20,7) GLOB '.[0-9][0-9][0-9][0-9][0-9][0-9]'))
        AND strftime('%Y-%m-%dT%H:%M:%S', substr(at,1,19), '+0 seconds') IS substr(at,1,19)
    ),
    PRIMARY KEY(entity_id,version_uid,project_id,task_id,role,revision),
    FOREIGN KEY(entity_id,version_uid,project_id,task_id,role)
        REFERENCES artifact_tasks(entity_id,version_uid,project_id,task_id,role)
) WITHOUT ROWID;
CREATE TRIGGER artifact_task_events_append BEFORE INSERT ON artifact_task_events
WHEN NEW.revision != 1 + coalesce((
    SELECT max(revision) FROM artifact_task_events
    WHERE entity_id=NEW.entity_id AND version_uid=NEW.version_uid AND project_id=NEW.project_id
          AND task_id=NEW.task_id AND role=NEW.role
), 0)
BEGIN
    SELECT RAISE(ABORT,'Artifact task revisions must be consecutive');
END;
CREATE TRIGGER artifact_task_events_update BEFORE UPDATE ON artifact_task_events
BEGIN
    SELECT RAISE(ABORT,'Artifact task corrections are append-only');
END;
CREATE TRIGGER artifact_task_events_delete BEFORE DELETE ON artifact_task_events
BEGIN
    SELECT RAISE(ABORT,'Artifact task corrections are append-only');
END;
