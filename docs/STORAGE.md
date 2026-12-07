<a id="рост-хранилища-и-обслуживание-индексов"></a>
# Storage growth and index maintenance

English | [Русский](STORAGE.ru.md)

The workspace artifact store keeps versioned reports, benchmarks and their files.
Since schema 6, Richi records project membership, task participation and exact file dependencies in SQLite.
Schema 7 adds an append-only history of withdrawals and reinstatements of version-specific task uses. The catalog and graph read active roles from that history.
File bytes live at `<data_dir>/artifacts/stores/<uuid>/blobs/sha256/<prefix>/<sha256>`.
Use `richi artifact backup` to capture the catalog, reachable files (including versions referenced by scenario steps on schema 8) and Git snapshots referenced by entries or their history together. Attach standalone worktree captures to an entry before backup, or save their bytes separately.
[Artifact commands and recovery](../skills/richi/references/ARTIFACTS.md)

The [synthetic retrieval/storage experiment](RETRIEVAL_STORAGE_EVAL.md) includes
measured revision growth and verifies that maintenance preserves canonical data.

Richi separates current knowledge, immutable revision history, indexes, the SQLite
write-ahead log, backups and captured evidence. A large workspace directory does
not necessarily mean a large searchable database. These commands observe the
selected workspace only and never inspect another workspace to complete a report.

```sh
richi storage stats
richi storage stats --deep --files --max-chars 8000
richi storage optimize
richi storage optimize --apply
```

`storage optimize` without `--apply` only describes the plan. The explicit apply
backs up SQLite first, then maintains indexes in one write transaction. No live
knowledge is deleted, summarized, moved or marked superseded. Application schema,
schema version, record IDs, rowids, history and idempotency events stay unchanged.
SQLite may update its own planner statistics. No speed or disk-size improvement is
promised: an already healthy index may have nothing to optimize.

<a id="отчёт-о-размере"></a>
## Size report

`storage stats` opens a read transaction. It reports:

- Resolved workspace and database, observation time, SQLite/schema version and
  configured search backend.
- SQLite page size, page count and free-page count. `allocated_bytes` is page size
  times page count; `free_page_bytes` is reusable space inside the database.
- Filesystem sizes of the main database, WAL and shared-memory sidecar separately.
- Counts of current cards/links, revision history, idempotency events and
  scenario run/step/event rows (on schema 8).

The page snapshot and filesystem observations happen at different moments;
concurrent writes may make the figures differ. Main-file bytes alone can omit
committed pages still in WAL. Do not add WAL to logical table payloads and call
that “unique knowledge size.” Free pages and unused bytes within occupied pages
are also different measurements.

`--deep` additionally scans selected text columns for **UTF-8 byte counts**
(including `scenario_runs`, `scenario_steps` and `scenario_events` on schema 8)
and uses the optional `dbstat` virtual table to attribute allocated pages to
current records, history, FTS, derived rebuildable indexes (`derived_indexes`),
idempotency, scenarios, secondary indexes, and metadata/links. History
attribution includes its indexes. The report names the columns measured: these
logical text totals exclude some scalar columns and are neither complete row sizes
nor physical allocation. `dbstat` excludes freelist pages, WAL and external files.
Without that SQLite capability the report says `unavailable`; it does not report
zero bytes or enable an extension.

`--files` reports the following areas under `files.areas`. The first four paths
start in the directory containing the selected SQLite database.

| Directory | Purpose |
|---|---|
| `backups/` | SQLite restore copies |
| `artifacts/git/` | Captured working-tree bytes |
| `evaluations/` | Local benchmark inputs and results |
| `runtime/` | Workspace runtime files |

For a registered artifact store, `artifact_objects` under `files.areas` (`files.areas.artifact_objects.bytes`) sums the on-disk regular-file lengths under `<data_dir>/artifacts/stores/<uuid>/blobs/sha256/`, after bzip2 compression and including any unreachable orphan files. Richi reads `data_dir` and the store UUID from the workspace registration; this directory can sit on a different volume from SQLite. Multiple versions referencing the same digest share one stored object.

Separately, the top-level `artifact_objects` section reports catalog totals before compression: `logical_bytes` sums original sizes across every file reference, while `unique_bytes` and `unique_objects` count each distinct SHA-256 once. To verify reachable objects and compare `unique_bytes` with on-disk `stored_bytes` (excluding orphans), run `richi artifact verify`.

No file contents, card text, titles, source URLs or custom schema names are emitted.
The workspace/database path is explicit. The inventory uses directory descriptors
and refuses symbolic links at every traversed level. Special files are skipped.
It counts regular-file logical sizes, so hard links count once per directory entry;
this is not filesystem block usage or a recursive inventory of the whole home.
Missing known directories are reported as absent. Unreadable or linked directories
and interrupted scans are incomplete, not zero-total proofs.

Database scans have a cooperative five-second SQLite progress budget. Directory
scans share a two-second/10,000-entry budget and a depth limit of 32. These limits
are checked during work, not a strict wall-clock guarantee for operating-system
calls or lock acquisition. Partial SQL counts are omitted, not filled with zeros.
`coverage.database_complete`, `coverage.files_complete`, and nested file/deep
coverage describe what was observed. Missing `dbstat` means deep coverage is
incomplete even when logical byte counts succeeded.

`--max-chars` is 2,000–100,000, default 8,000. It bounds the actual serialized JSON,
including the final newline and the selected compact/pretty format. Optional whole
sections can be omitted with `budget.omitted_sections` and
`coverage.output_complete: false`; identifiers and paths are never silently cut.
A scope that cannot fit fails with a request for a larger budget.

A single report measures size, not growth. Save dated reports outside source and
compare like-for-like scope/coverage before estimating growth per day. Reading
statistics does not checkpoint, run integrity checks, hash evidence, repair
indexes, alter knowledge or create backups.

<a id="явная-оптимизация"></a>
## Explicit optimize

The plan names two possible operations:

1. FTS5 `optimize` merges the existing full-text index segments when the configured
   backend is FTS5 (or `fts_rebuild` rebuilds `entries_fts` from canonical `entries`
   and merges segments when external-content FTS5 drift is detected). A scan-only
   backend skips this operation.
2. `PRAGMA optimize` asks SQLite to maintain useful planner statistics. SQLite
   3.32–3.45 uses an `analysis_limit` of 400; 3.46+ uses `optimize=0x10002` with the
   same configured limit and SQLite's own bounded-analysis behavior. Earlier
   versions skip this step because bounded analysis is unavailable. The previous
   connection-level analysis limit is restored afterward. `completed` means the
   pragma completed, not that SQLite necessarily analyzed a table.

`--apply` is workspace-wide and rejects `--project-path`. It requires a writable
connection and no pre-existing transaction. Before index work it calls Richi's
consistent SQLite backup API, checks backup integrity and keeps the returned copy
in `backups/`. Backup failure stops before index mutation. The response budget is
checked before the backup/write phase.

The subsequent index transaction is atomic: an error, busy writer or SQLite
progress interruption rolls it back and retains the backup. Index SQL has a
cooperative 30-second progress deadline; backup duration and lock waiting are
separate. The apply result includes the backup path and completed/skipped actions.
Ordinary busy-timeout behavior still applies. A successful apply preserves all
knowledge/history/event payloads and rowids; it may alter FTS pages, SQLite planner
statistics, WAL and file sizes. More bytes immediately after index maintenance
are possible and do not by themselves indicate a regression.

This command does **not** run VACUUM, manually checkpoint WAL, delete backups or
artifacts, drop/rebuild schema, advance verification dates or repair a corrupt
table B-tree. `check` verifies SQLite page integrity, foreign keys, external-content FTS5
postings and docsize rows, and installed derived indexes (`search_index`,
`source_anchors`, `semantic_index`, and artifact short links) on a read-only snapshot.

SQLite backups do not include `artifacts/git/` or repository objects needed to
reopen historical code evidence. Keep those with any complete restoration plan.
Do not manually remove active `-wal` or `-shm` files.

<a id="как-возникает-рост"></a>
## How growth happens

Each changed entry/entity/edge retains its full previous and new JSON payloads in
append-only history. With a roughly constant payload size P, a modification adds
about 2P of logical history text, before page/index overhead. Even a small date or
state edit can copy a large card. Unchanged retries already avoid another history
revision; a new idempotency event ID can still add an event record.

FTS currently indexes current entry text from all knowledge states. Ordinary
query filters determine which states appear. Marking a card superseded retains
its text, sources and history; it is not storage reclamation. Backups are complete
SQLite snapshots, so multiple backups can exceed the active database size.
Captured Git bytes are content-addressed and deduplicate identical content;
distinct captured versions remain separate.

Before automatic retention, measure these sources independently. Never infer
that old, long, rarely returned or superseded knowledge can be deleted safely.

<a id="следующие-изменения-для-оценки"></a>
## Next changes to evaluate

`entries_fts_update` uses a `WHEN` guard over `(rowid, id, title, summary, jira_key,
tags, aliases)`, so board transitions (`work_state`), `verified_at` updates and
`sources` edits do not rewrite FTS5 segments. `richi migrate` upgrades older
unconditional `entries_fts_update` triggers in place on schema 8 after writing a
verified SQLite backup.

Longer-term revision payload deduplication or a cold archive needs a separate
schema design, restore checks, historical source closure and stable ID lookup.
Current append-only triggers intentionally reject deleting history. `superseded`
means replaced knowledge, not a cold-storage retention label.

Do not garbage-collect Git blobs from only current-card references: histories may
still reference them, and capture can precede attachment. Backup retention needs
an explicit policy that preserves verified/pinned restore points. Idempotency
records also cannot be pruned casually: old event IDs would cease to replay.

VACUUM is deliberately excluded. Current entries use a text primary key and
implicit rowid while external-content FTS uses that rowid. SQLite documents that
VACUUM can change implicit rowids; a safe compaction design must establish stable
rowids or verify/rebuild FTS appropriately, and account for temporary disk space,
locking and recovery. Do not treat arbitrary VACUUM as a harmless cleanup.

Use synthetic fixtures to vary current record count, payload size, graph fanout
and revisions per card independently. Measure metadata-only writes, text writes,
unchanged retries, unique event IDs, and duplicate/unique evidence bytes. Compare
current/history/FTS/WAL/file growth, write/read latency and recall correctness,
including concurrent readers. Fresh-process timing is not necessarily a cold
filesystem-cache measurement. Public fixtures must contain no personal knowledge.

<a id="storage-engine-scale-ladder"></a>
<a id="лестница-движков-хранения"></a>
<a id="лестница-движков-хранения-по-масштабу"></a>
## Storage engine scale ladder

Richi selects storage engines by measured workload thresholds rather than replacing
its zero-dependency local core prematurely:

1. **Tier 1 — Local workspace default (Richi 1.x–2.0)**: one single-file SQLite
   database per workspace, content-addressed SHA-256 artifact blobs (with adaptive
   `bzip2-9` compression), rebuildable derived indexes (`entries_fts`,
   `search_index`, `source_anchors`, `semantic_index`), and a single local IPC
   writer when 16–32 concurrent agents write simultaneously (`p95` 3.6–7.6 ms).
   Core runtime keeps `dependencies = []` (`py3-none-any.whl`).
2. **Tier 2 — Optional local analytical plugin (outside the stdlib wheel)**:
   embedded read-only DuckDB (native on macOS and Linux, no daemon or Docker,
   reading `memory.sqlite3` and local Parquet directly) — introduced only when a
   local profiler or trace plugin must aggregate tens of millions of rows beyond
   SQLite's interactive budget.
3. **Tier 3 — Shared team cloud (5–200 engineers)**: standard server PostgreSQL
   (`SERIALIZABLE`, `SELECT ... FOR UPDATE`, row-level security, WAL PITR,
   `pgvector` and FTS) as the single transactional system of record, paired with
   S3-compatible object storage for content-addressed artifact blobs.
4. **Tier 4 — Enterprise search-analytics replica (hundreds of engineers, tens of
   millions of artifact fragments, scenario logs and telemetry spans)**:
   SereneDB (Apache 2.0) attached as a dedicated search/OLAP read replica fed by
   PostgreSQL logical replication and S3/Parquet instead of operating separate
   Elasticsearch and ClickHouse clusters. External user-managed SereneDB clusters
   connect earlier through the standard PostgreSQL wire adapter in analytical
   overlays.

<a id="справочники-sqlite"></a>
## SQLite references

- [PRAGMA optimize and analysis limits](https://www.sqlite.org/pragma.html#pragma_optimize)
- [FTS5 optimize command](https://www.sqlite.org/fts5.html#the_optimize_command)
- [DBSTAT virtual table](https://www.sqlite.org/dbstat.html)
- [Online Backup API](https://www.sqlite.org/backup.html)
- [Write-ahead logging](https://www.sqlite.org/wal.html)
- [VACUUM and implicit rowids](https://www.sqlite.org/lang_vacuum.html)
