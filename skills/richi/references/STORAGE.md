# Storage size and explicit index maintenance

English | [Русский](STORAGE.ru.md)

Use for requested storage diagnosis or maintenance, not before ordinary searches.
Workspace selection follows [SKILL.md](../SKILL.md). These operations cover the
selected workspace database, even when a project path validates membership.

```sh
richi --compact-json storage stats --deep --files --max-chars 8000
richi --compact-json storage optimize
# Only within authorized index maintenance:
richi --compact-json storage optimize --apply
```

The `task_checkpoints` section counts project-task journals, current topics,
total revisions and current trials in progress. For individual trials, use
`punisher` with `--stale-days` to identify topics that remain in progress past
the review interval. It also flags closed tasks with unresolved topics.

`stats` is read-only. Default counts and page/file sizes are separate;
`--deep` adds logical text bytes and optional physical page attribution
(separating `fts`, rebuildable `derived_indexes`, `secondary_indexes`,
`current_records`, `history`, `idempotency`, `scenarios`, and `metadata_and_links`);
`--files` inventories bounded known directories without reading content or
following links. Inspect `coverage`, `budget.omitted_sections` and unavailable
capabilities. One observation is size, not a growth rate. Filesystem and database
observations are not one atomic snapshot. WAL, free pages, history, backups and
evaluation files must not be conflated with current searchable knowledge.

In `files.areas`, the paths for backups, Git snapshots, evaluations and runtime files
start beside SQLite. For a registered artifact store, `artifact_objects` under `files.areas`
(`files.areas.artifact_objects.bytes`) sums on-disk file lengths under
`<data_dir>/artifacts/stores/<uuid>/blobs/sha256/` using the registered data directory and
store UUID, after compression and including unreachable orphan files. Compare it with the
top-level catalog section `artifact_objects`, where `logical_bytes` sums original bytes
across all file references and `unique_bytes` (with `unique_objects`) counts each distinct
SHA-256 once before compression. Run `richi artifact verify` for verified reachable
`unique_bytes` and `stored_bytes`.

`optimize` defaults to a read-only plan. Explicit `--apply` rejects
`--project-path`, creates a verified SQLite backup, then performs supported
FTS/planner index maintenance in an atomic transaction. SQLite planner statistics
may change. Failure rolls back index work and retains the backup. It does not
delete knowledge/history/events/files, VACUUM, checkpoint, migrate application
schema or advance verification dates. A successful operation does not prove a
speed or disk-size improvement; compare relevant measurements.

Backups do not include Git evidence blobs or repository objects. Preserve those
for restoration. Never manually delete WAL/SHM, prune immutable history or
idempotency events, or collect Git blobs based only on current records. Historical
references and capture-before-attach can still require them. A cold archive needs
a separate reviewed retention and restoration contract. For semantic cleanup use
[MEMORY_AUDIT.md](MEMORY_AUDIT.md) and [MAINTENANCE.md](MAINTENANCE.md). For engine
selection thresholds across local SQLite, optional read-only DuckDB, team PostgreSQL,
and enterprise SereneDB replicas, see `docs/STORAGE.md#storage-engine-scale-ladder`.
