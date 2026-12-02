<a id="перенос-существующей-памяти-на-richi"></a>
# Migrating existing memory to Richi

English | [Русский](MIGRATION.ru.md)

All access should use the installed `richi` command: terminals, agents and the
map shortcut use one package and one configuration. Wrappers for the former
Python scripts are no longer installed. Migration preserves accumulated
knowledge, history, captured Git bytes and other local materials.

<a id="подготовка"></a>
## Preparation

1. Install Richi normally with `pip install .` in a dedicated Python environment
   using the [installation guide](INSTALLATION.md). If you previously used an
   editable installation, reinstall with `pip install --force-reinstall /path/to/Richi`.
   To develop features, set `development.source` and enable `dev` with
   `richi config set`; the installation remains fixed.
2. Record the existing database path. Use an ordinary terminal without
   `RICHI_DB`, `RICHI_CONFIG` or `RICHI_DATA_DIR` for the migration commands.
   The explicit `-w default` allows a database path for these commands even
   when the terminal normally selects a named workspace.

   ```sh
   richi -w default --db /path/to/old-data/memory.sqlite3 check
   richi -w default --db /path/to/old-data/memory.sqlite3 project list
   richi -w default --db /path/to/old-data/memory.sqlite3 recall 'known decision'
   ```

3. Save the previous config, agent instructions and shortcut for diagnostics.
   Record the project list and several known entries to verify after migration.
4. Pause tasks writing to the old database and stop map servers using it. Do not
   let the old and new locations become two independently maintained copies of
   memory.

<a id="перенос-данных"></a>
## Moving data

### Moving a registered artifact store

For schema 6 or later and the earlier schema 4 artifact development store, create a bundle with `richi -w NAME artifact backup --output /path/to/bundle`. For a draft schema 4 source, create the bundle with its original runtime or migrate the source explicitly first. Save the private workspace configuration and its `artifact-stores.json` registration, including the original UUID, separately. Record a known file URI and entry ID before moving.

In a clean destination profile, run `richi workspace create NAME` before copying a named workspace configuration. This registers the name in `workspaces.json`. Leave its database uninitialized.

In the destination profile prepare an empty destination and restore the configuration and registration with the same UUID. Adjust the registration key and paths using the [artifact recovery procedure](../skills/richi/references/ARTIFACTS.md#recovery). Run `richi -w NAME artifact restore /path/to/bundle`. Run `artifact verify`, read the known URI with `artifact cat`, and open the entry with `entry get`. Retain the source until these checks pass. Transfer any Git snapshots awaiting attachment to an entry separately.

### Moving a pre-artifact database

When an unregistered database has multiple hard links, Richi stops before opening SQLite. For migration, use a verified standalone backup with one filename. Make the backup with the previous runtime using the database name that owns its journals. Stop other processes first and retain the original database and its journals. Once a store is registered, Richi uses its registered name even when invoked through another link to the same file. [SQLite on database names and journals](https://sqlite.org/howtocorrupt.html#multiple_links_to_the_same_file)

Choose the destination before copying the database.

- For `default`, choose a permanent directory outside the source checkout, the
  Python environment and other workspaces. Create the directory if needed.
- For a named workspace, run `richi workspace create NAME` if it is new, then
  `richi -w NAME workspace current`. Use the reported `database` path as the
  destination. It must still be unused (`initialized: false`). The backup
  creates the database, so skip `init`.

Replace the example paths below with the source file and your chosen destination.

```sh
richi -w default --db /path/to/old-data/memory.sqlite3 backup \
  --output /path/to/richi-data/memory.sqlite3
richi -w default --db /path/to/richi-data/memory.sqlite3 check
```

`backup` uses SQLite's backup API and does not overwrite an existing file.
Copying only a live `.sqlite3` file through a file manager does not guarantee
consistency under WAL. Keep the source database as a backup until checks finish;
do not move its old `-wal` and `-shm` files to the new database.

Preserve the directory structure of associated data:

- `artifacts/git/` with all captured code bytes;
- existing `backups/`, archives and local reports;
- private evaluation sets, their original snapshots, expectations and results;
- documents, manifests and other materials referenced by sources.

A SQLite backup does not include these files. Compare file lists and hashes after
copying; then verify that several captured Git sources can still be read. Required
Git objects in registered repositories must remain available too. Do not move
PID files, sockets or locks from the old `runtime/`: the new server creates its
own state at startup.

Absolute references to previous local documents may require retaining an archive
at the old path or correcting specific verified references. Do not bulk-rewrite
historical provenance or assign it a new HEAD. Source-check manifests are bound
to the database path: retain the old manifests as history and create a new
baseline with `sources snapshot` for the new location. Do not rewrite private
evaluation snapshots or expectations to obtain passing results; keep the new
execution configuration separately.

<a id="переключение-команды-агента-и-карты"></a>
## Switching the command, agent and map

1. For `default`, use `richi -w default workspace current` to find its registered
   `config_file` and set the `database` field there to the new absolute path.
   Create the JSON file and its parent directory if needed. Preserve other
   settings in an existing file. A named workspace already points to its assigned
   database. Remove direct storage overrides from the agent environment too.
2. For Codex, Claude Code, Cursor and Antigravity, follow the [managed setup](SETUP.md) to
   install or adopt the skill. For a manually integrated client, preserve any
   local additions, copy the `skills/richi` directory into the client's skills folder,
   and move your old `project-memory` copy outside that folder. Update any project
   instructions that explicitly invoke the skill by its old name.
   Replace calls to old `memory.py`,
   `serve.py` and `launch_map.py` scripts in project instructions with direct
   `richi` commands. Preserve write permissions and source-verification rules.
3. In a terminal, run `richi -w NAME config show` and `richi -w NAME check`,
   replacing `NAME` with the destination workspace. In a new chat, choose that
   workspace and check the same database with `richi config show` and
   `richi check`. In Cursor, pass the exact `--chat` from this chat's
   `sessionStart` hook immediately after `richi` on every call.
4. Point the map shortcut to `richi -w NAME map` for that workspace. A GUI
   shortcut may need the absolute path to `richi` if it has a different PATH.
5. Repeat known queries, compare projects and entries, and open the map, sources,
   history and diffs. Confirm that the new server uses the new database.
6. Remove previous executable scripts and wrappers from active paths. You can
   retain an archive of the original tool as local historical material. Update
   instructions in open chats or explicitly tell them to use installed `richi`;
   old calls are no longer redirected.

If a registered project's checkout moves, update the complete `project` object
with `project upsert`, preserving the other fields. Independent clones are not
automatically treated as the same repository. See the
[Git reference](../skills/richi/references/GIT.md).

<a id="схема-базы-и-исправление-ошибок-переноса"></a>
## Database schema and migration recovery

In a regular terminal, run `richi -w NAME config show` to verify the workspace,
database path and selected runtime. Use `richi -w NAME check` to check the store
with that runtime. Replace `NAME` with the workspace you intend to change.

Before upgrading a registered schema 6 or 7 store, save a full artifact bundle and its private registration so the previous runtime can restore it. To upgrade schemas 1–7, run `richi -w NAME migrate` with a runtime that supports schema 8. It creates a verified SQLite backup, reports its path and preserves tracker cards, board assignments, receipts, artifact catalog registrations and scenario definition logs. An earlier schema 4 artifact catalog upgrades using its original registration and UUID. Run `richi -w NAME check` afterwards. Repeating migration on the complete schema 8 returns `existing`. [Migration diagnostics](../skills/richi/references/GRAPH.md#tracker-index)

If you tested an early schema 7 build that recorded only numeric task-use revisions, upgrade every client and run `richi -w NAME migrate` once. The migration keeps the earlier corrections in the audit history. Read that history before issuing a new correction. A fresh restore upgrades the staged copy of an early bundle.

Switching `dev` changes the runtime and leaves the database at its current schema.
Before switching back, check the installed release's supported schemas. For
example, 1.3.0 supports schemas 1–6. If it refuses a schema 8 store after
`richi -w NAME config set dev false`, re-enable the development runtime that
supported it or install a compatible release. Then verify the path and run
`check` again. To recover data as of the migration, follow the
[backup restoration procedure](UPDATES.md#forward-only).

Before writes resume, you can return to the original workspace or restore the
previous `database` setting in `default`. After new entries appear in the new store,
restoring the old copy over it would lose other agents' work. First stop writes
and preserve both databases, then investigate differences through normal commands
and history. Use `expected_updated_at` for targeted record corrections. An old
archive must not become the working store again because of a forgotten shortcut
or instruction.
