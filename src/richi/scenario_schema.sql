-- Scenario runs, step state and unified scenario journal (schema version 8).
CREATE TABLE IF NOT EXISTS scenario_runs (
    id TEXT PRIMARY KEY
    , scenario_id TEXT NOT NULL
    , scope TEXT NOT NULL CHECK (scope IN ('global', 'project', 'builtin'))
    , project_id TEXT
    , scenario_version INTEGER NOT NULL
    , scenario_sha256 TEXT NOT NULL
    , run_kind TEXT NOT NULL DEFAULT 'prod' CHECK (run_kind IN ('prod', 'eval', 'fork'))
    , parent_run_id TEXT REFERENCES scenario_runs(id) ON DELETE SET NULL
    , fork_from TEXT
    , origin_unowned INTEGER NOT NULL DEFAULT 0 CHECK (origin_unowned IN (0, 1))
    , definition_json TEXT NOT NULL CHECK (json_valid(definition_json))
    , inputs_json TEXT NOT NULL CHECK (json_valid(inputs_json))
    , meta_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(meta_json))
    , feedback_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(feedback_json))
    , status TEXT NOT NULL CHECK (status IN ('running', 'waiting', 'paused', 'done', 'failed', 'cancelled'))
    , task_entry_id TEXT
    , user_task_id TEXT
    , created_by_chat TEXT
    , created_by_agent TEXT
    , created_at TEXT NOT NULL
    , updated_at TEXT NOT NULL
    , revision INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS scenario_steps (
    run_id TEXT NOT NULL REFERENCES scenario_runs(id) ON DELETE CASCADE
    , step_key TEXT NOT NULL
    , step_id TEXT NOT NULL
    , position INTEGER NOT NULL
    , matrix_index INTEGER
    , matrix_json TEXT CHECK (matrix_json IS NULL OR json_valid(matrix_json))
    , type TEXT NOT NULL
    , status TEXT NOT NULL CHECK (status IN ('pending', 'ready', 'claimed', 'waiting_human', 'done', 'failed', 'skipped', 'blocked'))
    , executor_role TEXT NOT NULL
    , executor_agent TEXT
    , claimed_by_chat TEXT
    , claimed_by_agent TEXT
    , lease_until TEXT
    , baseline_fingerprints_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(baseline_fingerprints_json))
    , attempts INTEGER NOT NULL DEFAULT 0
    , rejections INTEGER NOT NULL DEFAULT 0
    , stop_continuations INTEGER NOT NULL DEFAULT 0
    , result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json))
    , reason TEXT
    , started_at TEXT
    , finished_at TEXT
    , PRIMARY KEY (run_id, step_key)
);

CREATE TABLE IF NOT EXISTS scenario_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT
    , at TEXT NOT NULL
    , scenario_id TEXT
    , run_id TEXT
    , step_key TEXT
    , action TEXT NOT NULL
    , chat TEXT
    , agent TEXT
    , detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_scenario_runs_status_project ON scenario_runs(status, project_id, run_kind);
CREATE INDEX IF NOT EXISTS idx_scenario_runs_kind_created ON scenario_runs(run_kind, project_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_scenario_runs_parent ON scenario_runs(parent_run_id) WHERE parent_run_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_scenario_runs_chat ON scenario_runs(created_by_chat);
CREATE INDEX IF NOT EXISTS idx_scenario_runs_scenario ON scenario_runs(scenario_id, project_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_scenario_runs_created ON scenario_runs(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_scenario_runs_updated ON scenario_runs(updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_scenario_runs_user_task ON scenario_runs(user_task_id, updated_at DESC, id DESC) WHERE user_task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_scenario_steps_run_status ON scenario_steps(run_id, status);
CREATE INDEX IF NOT EXISTS idx_scenario_steps_claimed_chat ON scenario_steps(claimed_by_chat, status) WHERE claimed_by_chat IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_scenario_steps_executor_agent ON scenario_steps(status, executor_agent) WHERE executor_agent IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_scenario_events_at ON scenario_events(at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_scenario_events_run ON scenario_events(run_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_scenario_events_scenario ON scenario_events(scenario_id, id DESC);
