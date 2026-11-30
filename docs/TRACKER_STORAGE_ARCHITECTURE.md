# Richi task storage for concurrent local agents

English | [Русский](TRACKER_STORAGE_ARCHITECTURE.ru.md) · 30 November 2026 · Platform 2.0 architecture proposal

**Pilot decision.** One person uses one computer. Codex, Claude, Cursor and other agents can update tasks at the same time, including across projects in one workspace. Keep tasks and typed relationships together in the workspace's existing SQLite database. Give agents and the UI one command handler. For concurrent access, pilot one local writer process per active workspace. Readers use separate connections and short snapshots.

The earlier compatibility experiment showed that adding a link preserved an existing task. Two further experiments tested what happens when agents write simultaneously and when the graph grows. [Earlier research](PROJECT_BACKLOG_RESEARCH.md)

## Writes on one computer

Sixteen active agents might go hours without writing at the same instant. This stress test synchronized separate processes updating **different** tasks in bursts. Each operation invoked Richi's `memory.entry_put`, updated membership, full-text search and history, then committed individually. Richi uses WAL, `BEGIN IMMEDIATE` and a ten-second busy timeout. Projects in the same file share a write lock. [Richi transactions](../src/richi/memory.py) · [SQLite WAL concurrency](https://sqlite.org/wal.html#concurrency)

**Paired comparison.** Apple M4 Pro, 48 GB, Python 3.15.2, SQLite 3.54.1, local disk, 1,000 tasks and `synchronous=FULL` on every write connection. In direct mode each agent opened its own transaction. In the single-writer prototype each agent sent its command over local IPC. The owner acknowledged it after its individual commit. Both modes checked the expected task version. Processes and connections were already running. Each table cell shows the p95 in two runs of 40 synchronized rounds. The order was direct, single writer, single writer, direct.

| Simultaneous agents | Operations per run | Direct write p95, ms | Single writer, request to reply p95, ms |
| ---: | ---: | ---: | ---: |
| 1 | 40 | 0.34 / 0.37 | 0.37 / 0.45 |
| 16 | 640 | 94.50 / 92.24 | 3.58 / 3.70 |
| 32 | 1,280 | 151.10 / 142.97 | 7.56 / 7.59 |

Under contention, queuing before opening the transaction cost less than competing for the lock from different connections. A single client paid a small IPC cost. Production latency will also include finding the writer, connecting and starting the client. [Paired results](../evals/results/tracker-storage-owner-2026-11-30.json)

**What takes time.** A separate series on 3.54.1 measured 144 ms p95 for 16 direct writers in one project, including 142 ms p95 to acquire the lock. Across 16 projects in the same file, transaction p95 was 120 ms. Holding each transaction open for an extra 10 ms pushed p95 to 992 ms. With a compact graph reader running concurrently, writes took 120 ms p95 and graph reads 8 ms p95 at 1,000 tasks. These runs recorded zero lock timeouts. Starting a fresh installed Richi module for every CLI command in bursts of 16 gave **805 ms p95** across 128 calls. The timing starts at process launch and excludes chat integration and human input. [SQLite 3.54.1 results](../evals/results/tracker-storage-macos-sqlite354-2026-11-30.json)

A control using Python 3.9.6 and Apple's SQLite 3.43.2 build measured 23 ms p95 for 16 short direct writes and 203 ms with the extra 10 ms hold. The old build defaulted to `synchronous=NORMAL`, the newer one to `FULL`. Setting `FULL` explicitly on the older build yielded 24 ms p95. The interpreter, SQLite build, lock waits and OS conditions varied across series. Measure the shipping runtime to forecast a user's experience. [SQLite 3.43.2 results](../evals/results/tracker-storage-macos-sqlite343-2026-11-30.json)

## Board and graph as the workspace grows

The fixtures held 1,000, 10,000 and 100,000 short tasks across 16 projects. Each task had two outbound edges and some linked to a shared hub. The largest fixture had 206,249 explicit edges plus 100,000 project memberships. The fixtures used the real schema and triggers. Direct SQL seeding omitted each row's creation history, so file sizes do not estimate a user's archive size. Reads used warm caches. The paired queries had to return identical ordered rows in each of 31 repetitions.

| Operation on SQLite 3.54.1, ms | 1k tasks | 10k | 100k |
| --- | ---: | ---: | ---: |
| Current task card by ID, excluding history, p95 | 0.033 | 0.035 | 0.036 |
| Project board page, baseline SQL / indexed projection, p95 | 0.037 / 0.012 | 0.219 / 0.014 | 5.093 / 0.0355 |
| Ordinary task's edges, general query / type-specific SQL, p95 | 0.353 / 0.039 | 4.086 / 0.106 | 40.398 / 0.113 |
| Current compact graph, depth two, median of seven reads | 9.1 | 59.3 | 272.1 |

The ordinary task returned the same five relationships in each fixture. The general `graph_links` query plan scans a table in the part that reconstructs project membership from string references. When the endpoint is a task, the query can use the inbound and outbound edge indexes and look up `entry_projects` by task ID. For a hub with thousands of edges, this returned the same first 51 rows in 5.84 ms p95, compared with 46.64 ms for the general query. The 0.113 ms figure covers a single edge lookup. The full compact graph also checks states, walks neighbors, loads cards and applies response limits. All three graph responses were truncated. Any production change needs coverage for both edge directions, other node types, hypotheses, superseded records, limits and continuation hints. [Traversal](../src/richi/graph.py) · [Compact graph](../src/richi/graph_view.py) · [Query plans and results](../evals/results/tracker-storage-macos-sqlite354-2026-11-30.json)

The prototype board index uses project, state, modification time and ID. Write timings exclude the cost of keeping that projection up to date. The pilot can start with an ordinary project membership query and measure the board's actual sort order. Search measurements cover an exact synthetic FTS5 term filtered by project. Free-form Russian and English search, semantic retrieval, cold caches and large attachments need separate scenarios. [Schema](../src/richi/schema.sql) · [FTS5](https://sqlite.org/fts5.html)

## Transaction boundary and compatibility

1. **One task card.** Existing tasks keep their IDs, memberships, results and links. Record tracker participation explicitly. An empty state on an old entry is insufficient to add it to the backlog. Board and search views open the same card by ID. Board selection, execution status and confidence in a finding have distinct meanings. Give each transition an authoritative field. Preserve merge and release evidence independently of task closure.
2. **One command per transaction.** Promoting a to-do must atomically create or select the task, record its origin and project, append history and save the command receipt. Store the retry key, argument hash and resulting ID in the workspace. Replaying after a lost reply must return the original result. If two agents independently promote the same to-do, both may use different keys. For the “create or open the linked task” action, enforce one promotion per source and return its existing task ID. Today's `event_id` protects a single entry write, and graph updates have separate version checks. The composite operation needs a shared contract for the UI and every supported writing client. [Entry writes](../src/richi/memory.py) · [Edge writes](../src/richi/graph.py)
3. **Two agents acting on one task.** Check the expected revision, allowed prior state and current assignee inside the transaction. Identify the assignee by a particular run. If an agent disappears, allow an explicit handoff with a new revision. A late former assignee must be unable to close the new owner's task. With eight independent connections submitting distinct changes against one revision, one succeeded and seven received a conflict. This exercised the current version check. Assignment and owner validation are proposed work.
4. **Short lock duration.** Perform model calls, Git operations, network requests and large-file preparation before taking the write lock. Recheck the input revision at commit. End a graph read transaction before the user starts inspecting the result. Derived indexes can be built separately and published in a short transaction after checking the revision. Let callers see index lag. Opening a known ID reads the authoritative card.
5. **Writer lifecycle.** Use one owner per active workspace, a bounded queue, an explicit overload response and acknowledgment after commit. A client retries the same command key after a crash. Old and new dev runtimes need to agree on writer handoff. A client silently bypassing the queue would undermine predictable latency. Test recovery, lost replies, simultaneous starts and version compatibility between the CLI and the map.

### Failure experiments

| Event in a disposable store | Observed on both builds |
| --- | --- |
| Exception after writing the task and origin edge inside the transaction | The new card, edge and their history were absent. |
| Child exited before commit, bypassing cleanup | Reopening found no task, graph node, edge, entry receipt or corresponding history. |
| Child exited after commit and before the reply | Exactly one task and edge survived. Replaying the entry write with the same key returned the original receipt. |
| Reader held a snapshot across 96 updates | The reader still saw its original state. On 3.54.1 the WAL reached 6,147,072 bytes. Releasing the snapshot and explicitly checkpointing with truncation reclaimed it. |

A process crash and a power failure have different durability guarantees. WAL with `NORMAL` can lose acknowledged changes after power loss. To promise durable acknowledgment, set `FULL` explicitly on the writer, verify the target filesystem and test restoring the SQLite backup with its external artifacts. Before migration, validate old cards, history and edges on a copy, then check reopening and restore. These experiments simulated process death. Power-loss behavior comes from SQLite's documentation. [Synchronous guarantees](https://sqlite.org/pragma.html#pragma_synchronous) · [Online backup](https://sqlite.org/backup.html) · [Richi upgrades](UPDATES.md)

**The engine build matters.** SQLite documents a rare WAL-reset bug fixed in 3.51.3 and later, with backports to 3.50.7 and 3.44.6. The tested Apple 3.43.2 has a vendor suffix in its source ID. Its backport status requires vendor confirmation. Use a verified fixed build for the concurrent pilot and record the actual `sqlite_source_id()` and synchronous mode. A successful stress run cannot establish patch status. [SQLite's WAL-reset notice](https://sqlite.org/wal.html#walreset)

## When to reconsider

| Option | Decision trigger |
| --- | --- |
| SQLite with a local writer | Target topology for 2.0. Pilot the full path from connected agents and measure service queue time, transaction duration and recovery. Measure project-scoped search and graph expansion separately. |
| PostgreSQL server | Revisit when a shared server owns the data, clients operate remotely, or short serialized writes still exceed the agreed latency budget. MVCC and row-level locks allow updates to separate rows to proceed concurrently. Two claims on the same task still require a conditional transition. Sharing knowledge across machines is a future product decision. [MVCC](https://www.postgresql.org/docs/current/mvcc-intro.html) · [Row locks](https://www.postgresql.org/docs/current/explicit-locking.html) |
| Dedicated graph engine | Compare using real multi-hop questions if targeted SQL and bounded traversal miss the goal. Start the experiment with a rebuildable graph projection keyed by revision. Compare equal result completeness under equivalent cost limits. Variable-length paths can expand rapidly inside a graph engine too. [Neo4j path patterns](https://neo4j.com/docs/cypher-manual/current/patterns/variable-length-paths/) |

**Proposed pilot acceptance.** Reproduce 16 simultaneous commands and a separate burst of 32. Starting budgets for discussion are p95 under 100 ms from local service receipt to acknowledgment and under 250 ms for the first task neighborhood at 100,000 tasks. A lost reply, retry or owner handoff must produce exactly one logical change. Record p99, maximum, queue depth, timeouts, long-lived reads and WAL size. Include an agent, the map, an indexer and backups in the mixed test. A breakdown of missed budgets will distinguish client startup, graph traversal, write queuing and the engine itself. Portable IDs, explicit links, revisions and a command boundary keep the option of collaboration open. Replication and cross-machine conflict resolution need their own design.

**Reproduction.** To reproduce the published measurements, install commit `555d0f9` in a virtual environment. To compare the first tracker release, install commit `7107b39` (schema 4) in a separate environment. The board implementation uses schema 5. The default mode creates temporary stores and exercises the core, CLI, concurrent connections and abrupt worker exit. The second mode compares direct writes with local IPC on equal `FULL` settings. Choose new output paths. The PostgreSQL and Neo4j comparison draws on their architecture documentation. All timings are for SQLite on one Mac.

```sh
python evals/evaluate_tracker_storage.py --output /tmp/richi-tracker-run.json
python evals/evaluate_tracker_storage.py --compare-owner --output /tmp/richi-tracker-owner.json
```

[Benchmark](../evals/evaluate_tracker_storage.py) · [Raw aggregates and plans for 3.43.2](../evals/results/tracker-storage-macos-sqlite343-2026-11-30.json) · [3.54.1](../evals/results/tracker-storage-macos-sqlite354-2026-11-30.json) · [Writer comparison](../evals/results/tracker-storage-owner-2026-11-30.json)
