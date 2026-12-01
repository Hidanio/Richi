/* Schema 4. Tracker roles extend existing entries and project memberships. */
CREATE TABLE tracker_items (
    project_id TEXT NOT NULL
    , entry_id TEXT NOT NULL
    , role TEXT NOT NULL CHECK (role IN ('todo', 'task'))
    , state TEXT NOT NULL
    , task_id TEXT REFERENCES entries(id)
    , source_ref TEXT
    , PRIMARY KEY (project_id, entry_id)
    , FOREIGN KEY (entry_id, project_id) REFERENCES entry_projects(entry_id, project_id)
        DEFERRABLE INITIALLY DEFERRED
    , FOREIGN KEY (project_id, task_id) REFERENCES tracker_items(project_id, entry_id)
    , CHECK (
        (role = 'task' AND state = 'backlog' AND task_id IS NULL)
        OR (role = 'todo' AND (
            (state IN ('open', 'deferred') AND task_id IS NULL)
            OR (state = 'promoted' AND task_id IS NOT NULL AND task_id <> entry_id)
        ))
    )
)
;
CREATE INDEX tracker_items_queue ON tracker_items(project_id, role, state, entry_id)
;
CREATE INDEX tracker_items_entry ON tracker_items(entry_id, project_id)
;
CREATE INDEX tracker_items_target ON tracker_items(task_id, project_id) WHERE task_id IS NOT NULL
;
CREATE TABLE tracker_links (
    edge_id TEXT PRIMARY KEY NOT NULL REFERENCES graph_edges(id)
)
;
CREATE TABLE tracker_receipts (
    seq INTEGER PRIMARY KEY
    , request_id TEXT NOT NULL UNIQUE
    , project_id TEXT NOT NULL REFERENCES projects(id)
    , todo_id TEXT REFERENCES entries(id)
    , task_id TEXT REFERENCES entries(id)
    , recorded_at TEXT NOT NULL
    , changed INTEGER NOT NULL CHECK (changed IN (0, 1))
    , payload_hash TEXT NOT NULL
    , result_json TEXT NOT NULL
    , CHECK (todo_id IS NOT NULL OR task_id IS NOT NULL)
)
;
CREATE INDEX tracker_receipts_todo ON tracker_receipts(todo_id, seq) WHERE changed = 1
;
CREATE INDEX tracker_receipts_task ON tracker_receipts(task_id, seq) WHERE changed = 1
;
