/* One assignment per canonical task, including tasks tracked in multiple projects. */
CREATE TABLE tracker_board (
    task_id TEXT NOT NULL PRIMARY KEY REFERENCES entries(id)
    , stage TEXT NOT NULL CHECK (stage IN ('planned', 'in_progress', 'done'))
    , owner TEXT
    , revision INTEGER NOT NULL CHECK (typeof(revision) = 'integer' AND revision >= 1)
    , claim_id TEXT UNIQUE
    , result TEXT
    , CHECK (
        (stage = 'planned' AND owner IS NULL AND claim_id IS NULL AND result IS NULL)
        OR (stage = 'in_progress' AND owner IS NOT NULL AND length(owner) > 0
            AND claim_id IS NOT NULL AND length(claim_id) > 0 AND result IS NULL)
        OR (stage = 'done' AND owner IS NOT NULL AND length(owner) > 0
            AND claim_id IS NULL AND result IS NOT NULL AND length(trim(result)) > 0)
    )
)
;
CREATE INDEX tracker_board_stage ON tracker_board(stage, task_id)
;
