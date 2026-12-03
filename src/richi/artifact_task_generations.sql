-- Earlier schema-7 drafts recorded no request generation. Preserve their events;
-- only new corrections can identify the generation in which their request was read.
ALTER TABLE artifact_task_events ADD COLUMN request_generation TEXT;
CREATE TRIGGER artifact_task_events_generation BEFORE INSERT ON artifact_task_events
WHEN NEW.request_generation IS NULL OR NEW.request_generation IS NOT
     (SELECT value FROM metadata WHERE key='artifact_generation')
BEGIN
    SELECT RAISE(ABORT,'Expected the current workspace generation for a task correction');
END;
