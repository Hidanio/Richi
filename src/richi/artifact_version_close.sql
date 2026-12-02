CREATE TRIGGER artifact_version_close BEFORE UPDATE OF closed ON artifact_versions
WHEN NEW.closed=1 AND (
    NOT EXISTS (SELECT 1 FROM artifact_files
                WHERE entity_id=NEW.entity_id AND version_uid=NEW.version_uid)
    OR (NEW.entry_path IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM artifact_files
        WHERE entity_id=NEW.entity_id AND version_uid=NEW.version_uid AND path=NEW.entry_path))
)
BEGIN
    SELECT RAISE(ABORT,'Artifact version requires a complete manifest');
END;
