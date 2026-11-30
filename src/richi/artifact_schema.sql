CREATE TABLE artifact_catalog (
    entity_id TEXT PRIMARY KEY REFERENCES entities(id),
    artifact_type TEXT NOT NULL
);
CREATE TABLE artifact_versions (
    entity_id TEXT NOT NULL REFERENCES artifact_catalog(entity_id),
    version INTEGER NOT NULL CHECK(version > 0),
    version_uid TEXT NOT NULL UNIQUE,
    parent_uid TEXT,
    request_id TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(id),
    entry_path TEXT,
    repo_project TEXT REFERENCES projects(id),
    commit_oid TEXT,
    created_at TEXT NOT NULL,
    closed INTEGER NOT NULL DEFAULT 0 CHECK(closed IN (0,1)),
    PRIMARY KEY(entity_id,version),
    UNIQUE(entity_id,version_uid),
    FOREIGN KEY(entity_id,parent_uid) REFERENCES artifact_versions(entity_id,version_uid),
    CHECK((version=1) = (parent_uid IS NULL)),
    CHECK((repo_project IS NULL) = (commit_oid IS NULL))
);
CREATE TABLE artifact_blobs (
    sha256 TEXT PRIMARY KEY NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0)
);
CREATE TABLE artifact_files (
    entity_id TEXT NOT NULL,
    version_uid TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES artifact_blobs(sha256),
    mime TEXT NOT NULL,
    PRIMARY KEY(entity_id,version_uid,path),
    FOREIGN KEY(entity_id,version_uid) REFERENCES artifact_versions(entity_id,version_uid)
);
CREATE INDEX artifact_files_by_blob ON artifact_files(sha256,version_uid);
CREATE TABLE artifact_projects (
    entity_id TEXT NOT NULL REFERENCES artifact_catalog(entity_id),
    project_id TEXT NOT NULL REFERENCES projects(id),
    PRIMARY KEY(entity_id,project_id)
);
CREATE INDEX artifact_projects_by_project ON artifact_projects(project_id,entity_id);
CREATE TABLE artifact_tasks (
    entity_id TEXT NOT NULL,
    version_uid TEXT NOT NULL,
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('produced','used')),
    PRIMARY KEY(entity_id,version_uid,project_id,task_id,role),
    FOREIGN KEY(entity_id,version_uid) REFERENCES artifact_versions(entity_id,version_uid),
    FOREIGN KEY(entity_id,project_id) REFERENCES artifact_projects(entity_id,project_id),
    FOREIGN KEY(task_id,project_id) REFERENCES entry_projects(entry_id,project_id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX artifact_tasks_by_task ON artifact_tasks(task_id,project_id,role,entity_id,version_uid);
CREATE TABLE artifact_file_links (
    src_id TEXT NOT NULL, src_version_uid TEXT NOT NULL, src_path TEXT NOT NULL,
    relation TEXT NOT NULL CHECK(relation='uses'),
    dst_id TEXT NOT NULL, dst_version_uid TEXT NOT NULL, dst_path TEXT NOT NULL,
    PRIMARY KEY(src_id,src_version_uid,src_path,relation,dst_id,dst_version_uid,dst_path),
    FOREIGN KEY(src_id,src_version_uid,src_path) REFERENCES artifact_files(entity_id,version_uid,path),
    FOREIGN KEY(dst_id,dst_version_uid,dst_path) REFERENCES artifact_files(entity_id,version_uid,path)
);
CREATE INDEX artifact_file_links_incoming ON artifact_file_links(
    dst_id,dst_version_uid,dst_path,relation,src_id,src_version_uid,src_path
);
CREATE TRIGGER artifact_task_kind BEFORE UPDATE OF kind ON entries
WHEN NEW.kind != 'task' AND EXISTS(SELECT 1 FROM artifact_tasks WHERE task_id=OLD.id)
BEGIN
    SELECT RAISE(ABORT,'A linked artifact task must keep kind task');
END;
CREATE TRIGGER artifact_require_task BEFORE INSERT ON artifact_tasks
WHEN (SELECT kind FROM entries WHERE id=NEW.task_id) IS NOT 'task'
BEGIN
    SELECT RAISE(ABORT,'Expected a task entry');
END;
CREATE TRIGGER artifact_version_sealed BEFORE UPDATE ON artifact_versions WHEN OLD.closed=1
BEGIN
    SELECT RAISE(ABORT,'Artifact version is immutable');
END;
CREATE TRIGGER artifact_version_delete BEFORE DELETE ON artifact_versions
BEGIN
    SELECT RAISE(ABORT,'Artifact versions are append-only');
END;
CREATE TRIGGER artifact_files_sealed BEFORE INSERT ON artifact_files
WHEN (SELECT closed FROM artifact_versions WHERE version_uid=NEW.version_uid)=1
BEGIN
    SELECT RAISE(ABORT,'Artifact manifest is sealed');
END;
CREATE TRIGGER artifact_links_sealed BEFORE INSERT ON artifact_file_links
WHEN (SELECT closed FROM artifact_versions WHERE version_uid=NEW.src_version_uid)=1
BEGIN
    SELECT RAISE(ABORT,'File dependencies are sealed');
END;
CREATE TRIGGER artifact_files_update BEFORE UPDATE ON artifact_files
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_files_delete BEFORE DELETE ON artifact_files
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_blobs_update BEFORE UPDATE ON artifact_blobs
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_blobs_delete BEFORE DELETE ON artifact_blobs
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_file_links_update BEFORE UPDATE ON artifact_file_links
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_file_links_delete BEFORE DELETE ON artifact_file_links
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_catalog_update BEFORE UPDATE ON artifact_catalog
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_catalog_delete BEFORE DELETE ON artifact_catalog
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_projects_update BEFORE UPDATE ON artifact_projects
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_projects_delete BEFORE DELETE ON artifact_projects
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_tasks_update BEFORE UPDATE ON artifact_tasks
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;
CREATE TRIGGER artifact_tasks_delete BEFORE DELETE ON artifact_tasks
BEGIN
    SELECT RAISE(ABORT,'Artifact catalog records are append-only');
END;

CREATE TRIGGER artifact_version_parent BEFORE INSERT ON artifact_versions
WHEN NEW.closed!=0 OR NEW.version!=coalesce((SELECT max(version) FROM artifact_versions WHERE entity_id=NEW.entity_id),0)+1
OR NEW.parent_uid IS NOT (SELECT version_uid FROM artifact_versions WHERE entity_id=NEW.entity_id AND closed=1 ORDER BY version DESC LIMIT 1)
BEGIN
    SELECT RAISE(ABORT,'Artifact version must extend its current head');
END;
CREATE TRIGGER artifact_version_close BEFORE UPDATE OF closed ON artifact_versions WHEN NEW.closed=1 AND
(NOT EXISTS(SELECT 1 FROM artifact_files WHERE version_uid=NEW.version_uid)
 OR (NEW.entry_path IS NOT NULL AND NOT EXISTS(SELECT 1 FROM artifact_files WHERE version_uid=NEW.version_uid AND path=NEW.entry_path)))
BEGIN
    SELECT RAISE(ABORT,'Artifact version requires a complete manifest');
END;
CREATE TRIGGER artifact_task_phase BEFORE INSERT ON artifact_tasks
WHEN (SELECT closed FROM artifact_versions WHERE version_uid=NEW.version_uid) != (NEW.role='used')
BEGIN
    SELECT RAISE(ABORT,'Produced tasks are sealed on publication');
END;
CREATE TRIGGER artifact_require_published_input BEFORE INSERT ON artifact_file_links
WHEN (SELECT closed FROM artifact_versions WHERE version_uid=NEW.dst_version_uid) IS NOT 1
BEGIN
    SELECT RAISE(ABORT,'File dependencies require a published target');
END;
