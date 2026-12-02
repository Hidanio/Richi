<a id="граф-знаний-схема-2"></a>
# Knowledge graph, schemas 2 through 8

English | [Русский](GRAPH.ru.md)

The graph extends existing memory. Projects and entries stay in their own tables;
`graph_nodes` stores only references to them. Create an entity when an object—a
PR, metric, component, concept, tool, document or Jira task—needs its own card. If a task
already exists as an entry, use that node; no duplicate `jira` entity is needed.

Node references have a strict format:

| Node | Reference |
|---|---|
| Project `service-example` | `project:service-example` |
| Entry `task:ABC-123` | `entry:task:ABC-123` |
| Entity `pr:example-42` | `entity:pr:example-42` |

The identifier after the first colon is preserved in full. Project and entry
content is not copied into the graph. INSERT triggers create references for new
records, including records added by older CLI commands. Foreign keys prevent
edges from referring to missing nodes.

<a id="переход-с-версии-1"></a>
## Migrating an existing store

The public SQL view `graph_links` keeps its seven columns when a released store migrates.
If you customized the view, migration checks its result columns in order
(`id`, `native_id`, `from_ref`, `to_ref`, `kind`, `knowledge_state`, `origin`).
A mismatch rolls back the migration and keeps the backup. Put extra columns or a
different column order in a separately named view before retrying.
Richi also checks that the migrated schema can be read with the SQLite settings used
for artifact backups. If SQLite rejects an FTS5 `MATCH` filter inside `graph_links`,
keep that filter in a separate reporting query and retry the migration.
For the project of a projected artifact link, read `project_id` from `artifact_projected_links`.
Earlier artifact development stores retain the extra `project_id` column they exposed in `graph_links`.
A restored pre-artifact backup supports the commands of its original schema before the next migration.
Stores with an artifact catalog require their registered UUID at a registered path.

An installation on 1.0.1 first updates with `richi update apply`. Then, from any
working directory:

```sh
richi migrate
richi check
```

`migrate` first writes a verified copy of the store to `backups/` beside the
database, named after the schema the copy has (`memory-schema2-<time>.sqlite3`),
and reports its path as `backup`. Without the copy it changes nothing. Then it
migrates schemas 1–7 to schema 8 in one transaction. It preserves tracker cards, links, receipts and board assignments. An earlier artifact development store on schema 4 also retains its registered workspace UUID and published versions.
From schema 1 it adds the graph tables, indexes, triggers and references to
existing projects/entries. From schema 2 (through schema 5) it expands the entity-kind constraint
to allow `tool` and `artifact`. From schema 7 (or earlier) it adds `scenario_runs`,
`scenario_steps` and `scenario_events` and backfills pre-migration scenario
definition logs. IDs, payloads, history, graph links and existing search indexes
are preserved. Integrity and foreign keys are checked before and after the
change. An error rolls back the transaction and names the retained copy.
On an earlier schema 5 store, `migrate` backs up the store, installs the artifact catalog and scenario tables, and adds the index for
counting thoughts linked to a task. It preserves current board assignments and
receipts. If an earlier development build created schema 6, run `richi migrate`
to update the trigger that checks a version's manifest before publication.
On schema 7 and later the graph shows a task using a card while at least one version has an active use in the selected project. Migration preserves the workspace UUID, publication URIs and initial task roles, and installs the scenario tables.
Once schema 8 is complete, the command returns `existing` without
creating another backup. Run `richi check` to check integrity and foreign keys on the current schema.
Unknown versions are rejected before any copy is made.

When migration has to rebuild `entities`, it recognizes the table definitions
created by Richi. If the owner changed that definition, for example by adding a
generated column or an inline constraint, migration stops and reports the path
to the verified backup. The original table and its views remain usable.

The current runtime reads and writes schemas 1 through 8. Graph operations require
schema 2 or later. Writing a `tool` requires schema 3 or later; scenario runs require schema 8. New stores use schema 8.
Existing stores keep their schema across init, reads, dev mode and package updates.
To rehearse a migration of a pre-artifact store, make a separate copy with `richi backup`. For a registered artifact store, follow the [artifact recovery procedure](ARTIFACTS.md#recovery). In a regular
terminal, target that copy by absolute path, for example
`richi -w default --db /tmp/demo-copy.sqlite3 migrate`. A bound agent chat
rejects direct storage overrides such as `--db` with `chat_storage_override`.
Migration takes SQLite's write lock. Other writers wait within their timeout.

<a id="tracker-index"></a>
If migration reports that another schema object uses `tracker_items_source`,
the name is occupied by an object that cannot serve the required lookups.
Migration stops before making a backup or changing the store. Preserve the
original and investigate the custom schema on a separate copy.

**Returning to an earlier runtime.** Check that it supports the store's actual
schema. A runtime switch leaves the schema intact. The migration backup holds
the data as of the upgrade. Preserve subsequent writes before considering a
restore. [Backup restoration procedure](https://github.com/Hidanio/Richi/blob/main/docs/UPDATES.md#forward-only)

`schema.sql` contains the shared core; `graph_schema.sql` contains the graph
extension and `scenario_schema.sql` contains the scenario run tables for new stores. Use the CLI migration for existing stores, never run
these SQL files manually over them. The map's JSON wire format remains schema 2;
that version is independent of SQLite's `user_version`.

<a id="сущности"></a>
## Entities

```sh
richi entity put --json - <<'JSON'
{
  "id": "pr:example-42",
  "kind": "pull_request",
  "title": "PR 42: кеш повторяющихся запросов",
  "summary": "Изменение ожидает ревью; это ещё не означает выпуск в production.",
  "sources": [{"reference": "https://example.com/repo/pull/42", "type": "pull_request"}],
  "knowledge_state": "confirmed",
  "verified_at": "2026-09-30",
  "tags": ["cache"],
  "aliases": ["кеширование", "кэширование"]
}
JSON

richi entity get pr:example-42
```

Required fields are `id`, `kind`, `title`, `summary`. Allowed kinds:
`pull_request`, `metric`, `component`, `concept`, `tool`, `document`, `jira`. Other fields
are `sources`, `knowledge_state` (default `hypothesis`), `verified_at`, `tags`,
`aliases`, `expected_updated_at`.

An `artifact` entity is created when files are published. To edit its title or tags, preserve the full entity payload and supply its `expected_updated_at`. For a tag-only change, `artifact tag` accepts additions and removals directly. [Workspace artifacts](ARTIFACTS.md)

Sources use the same format as entries: an array of objects with required
`reference` and optional `label`, `type`, `observed_at`, `sha256` (for `"type": "artifact"` versions, files and short links, see [ARTIFACTS.md](ARTIFACTS.md#short-links)). Every new `confirmed`
entity requires at least one source. This checks that a reference exists;
it does not automatically verify claims.

Tool cards and their scenarios use the same fields, sources and history; their
authoring and canonical usage links are in [TOOLS.md](TOOLS.md).

<a id="рёбра"></a>
## Edges

`kind: concept` concepts also appear in the Encyclopedia section. Their direct
project scope is defined by a confirmed `used_in` edge from concept to project,
with a source. It is not inferred from graph connectivity. Definition format,
same-named meanings and versions are described in [ENCYCLOPEDIA.md](ENCYCLOPEDIA.md).

```sh
richi edge put --json - <<'JSON'
{
  "id": "pr42-implements-abc123",
  "from_ref": "entity:pr:example-42",
  "to_ref": "entry:task:ABC-123",
  "kind": "implements",
  "description": "PR содержит реализацию задачи; состояние выпуска проверяется отдельно.",
  "sources": [{"reference": "https://example.com/repo/pull/42"}],
  "knowledge_state": "confirmed",
  "verified_at": "2026-09-30"
}
JSON

richi edge get pr42-implements-abc123
```

All example objects and references are synthetic; endpoints must be created
first. Required fields are `id`, `from_ref`, `to_ref`, `kind`. `kind` is a free
string, for example `implements`, `measures`, `depends_on`, `documents`,
`supersedes`. Additional fields are `description`, `sources`, `knowledge_state`,
`verified_at`, `expected_updated_at`. `confirmed` requires a source. Direction
matters to the relationship's meaning; neighbor traversal follows both directions.

`entity put` and `edge put` accept a single object or array and fully replace
fields by ID, like `entry put`. A batch is atomic. `get` returns the complete
current card; `get ID --history` additionally returns immutable `before`/`after`
history. For updates, pass `expected_updated_at` from the latest read: a stale
time rejects the change. `null` means the card is expected to be absent. An
identical normalized record returns `unchanged` without changing time or history.
The new entity/edge commands do not accept `event_id`; content provides retry
idempotency, while `expected_updated_at` protects against stale updates.

For `originated_from` and `linked_to_task` edges created by the tracker, preserve both endpoints, `kind` and `knowledge_state`. Changing any of them is rejected even with the current `expected_updated_at`. You can update descriptions and sources using the usual replacement procedure. [Promoting a thought](TRACKER.md)

Existing `entry_projects` and `relations` appear automatically. An entry's
project link is named `belongs_to_project`: it expresses entry membership, not
a claim of technical or business impact. Edit these edges through
`entry put project_ids`; edit project relationships through `relation put`.
The API rejects a manual duplicate of an existing derived relationship. If a
derived relationship was created after a manual one, export preserves both with
different `id` and `origin`: their evidence and confidence can differ, so hiding
one merely because direction and kind match would be incorrect.

<a id="задача-и-подробные-записи"></a>
## Tasks and detailed records

A stable task entry contains current state. Independent investigations,
experiments and decision rationales use the existing entry kinds
`investigation`, `experiment`, `decision`; no separate investigation entity is
needed. Search indexes their current text, not the parent's older revisions.
Each record keeps its own sources, knowledge/work state, actual `project_ids`
and actual `jira_key` when it belongs to a Jira task.

The preferred relationship direction is detailed record → task:

```json
{
  "id": "pooling-experiment-part-of-abc123",
  "from_ref": "entry:experiment:pooling-abc123",
  "to_ref": "entry:task:ABC-123",
  "kind": "part_of",
  "description": "Эксперимент проверял вариант решения задачи ABC-123; отказ и условия сохранены в его карточке.",
  "sources": [{"reference": "https://example.com/reports/abc123-pooling", "type": "report"}],
  "knowledge_state": "confirmed",
  "expected_updated_at": null
}
```

This is a synthetic payload example for `edge put`; both endpoints must already
exist. A new ID with `expected_updated_at: null` is created only if absent. On
retry, first read and check the existing object, then reuse it or make a justified
edit with its current CAS. Do not submit an old update payload over a concurrent edit.

`part_of` asserts that material belongs to the task, not that the approach
succeeded. A failed outcome can be confirmed under verified conditions; an
untested approach remains a hypothesis. `supports`/`informs` are appropriate
only with a source supporting that meaning. Do not create a reverse edge solely
for navigation: `neighbors` reads both directions. Membership remains defined
by `project_ids`; graph adjacency does not expand strict `punisher --project` scope.

Before shortening the parent, create and verify all required detailed records,
edges and retrieval through original queries. Update the parent last with its
original `expected_updated_at`. Multiple entry/edge put commands do not form
one transaction; a CAS conflict requires rereading and reconciling new information.
The detailed procedure and provenance preservation are in [MAINTENANCE.md](MAINTENANCE.md).

<a id="экспорт-графа"></a>
## Graph export

For one known node, use [NEIGHBORS.md](NEIGHBORS.md).

```sh
richi graph export
richi graph export --project service-example
richi graph export --include-hypotheses
```

By default, export includes only `confirmed` entries, entities and edges.
Projects appear as confirmed items of the local catalog; this does not
additionally verify their descriptions. `--include-hypotheses` adds hypotheses;
`--include-superseded` adds superseded knowledge. The flags are independent.
If a filter excludes an endpoint, its edges are hidden as well.

Without a project filter, export covers all available nodes, starting with
projects. `--project ID` shows the selected project's connected component:
nearer nodes are added before farther ones. This can include several connected projects.

Each export reads one consistent snapshot in a transaction. Limits are 2000
nodes and 10000 edges. When a limit is reached, `truncated` and the corresponding
`limits` fields are set; edges whose endpoints are outside the returned nodes
are not emitted.

JSON result:

```json
{
  "schema_version": 2,
  "generated_at": "2026-09-30T00:00:00Z",
  "nodes": [],
  "edges": [],
  "truncated": false,
  "limits": {
    "max_nodes": 2000,
    "max_edges": 10000,
    "nodes_truncated": false,
    "edges_truncated": false
  },
  "scope": {
    "root": null,
    "depth": null,
    "selection": "all",
    "knowledge_states": ["confirmed"]
  }
}
```

A node contains `id` (the full reference), `native_id`, `node_type` (`project`,
`entry`, `entity`), `kind`, `title`, `summary`, `knowledge_state`, `work_state`,
`project_ids`, `sources`, `tags`, `aliases`, `verified_at`. Entries/entities also
have creation and update times. For entities without a direct canonical
membership, `project_ids` is empty: relationships are available through edges;
no additional memberships are invented.

An edge contains `id`, `from_ref`, `to_ref`, `kind`, `description`,
`knowledge_state`, `sources`, `verified_at`, `origin`, `provenance`. `origin` is
`explicit`, `project_relation` or `entry_project`; `provenance` identifies the
source table and ID. Export identifiers use the `edge:`, `relation:`,
`membership:` prefixes to avoid collisions. Pass the original ID to `edge get`,
without the export-added `edge:` prefix.

A membership edge keeps every source citation from its entry. For a citation
with measurements, `measurements_omitted` gives the count and `sources_ref`
identifies the entry node containing the full observations. An explicit edge
includes its own observations in full.

The interactive map is a separate view of this data: it draws nodes/edges and
shows sources when an element is selected. Export itself neither opens a server
nor changes knowledge. Visual proximity and a path between nodes do not establish
causality: the edge kind and its source define meaning. Older text `search`
continues searching entries; `recall` searches entries and entities and selects
a bounded neighborhood through explicit links. No separate FTS index for entities
has been added yet. See [RECALL.md](RECALL.md).
