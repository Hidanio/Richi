# Workspace artifacts

English | [Русский](ARTIFACTS.ru.md)

Use the installed CLI in the bound workspace. Run `richi help artifact` for the command tree. You can publish a single file, `-` (stdin with `--name`), or a directory of ordinary files. A report can record an exact input file from an earlier benchmark with `--uses report.md FILE_URI`, and a multi-file version can set its default file with `--entry-path`. Each version URI contains the workspace UUID and an immutable version UUID; copy exact URIs from the command's JSON output. All URIs and UUIDs below are synthetic examples.

When writes are authorized, use the workspace artifact store as the canonical home for engineering plans, review reports, experiment summaries, and reproducible JSON or CSV measurement tables instead of keeping deliverables only in agent-private folders (such as IDE brain or plan directories) or temporary paths. Every artifact belongs to a registered workspace project: associate it on creation via `--project ID`, global `--project-path PATH`, or a single-project `--task TASK`. Keep one stable `--id` across revisions of a plan or review (`v1` to `v2` via `--base REF` without changing `--title` or `--type`), pass `--task TASK` when applicable, and pass `--repo-project REPO_PROJECT --commit SHA` when a report evaluates a specific Git commit. If a host client needs a local copy to render inline previews, treat that file as a secondary mirror of the published workspace artifact.

```sh
richi artifact put ./report.md --id demo --base 0 --type report --title Report --project service-example --request-id trial1
richi artifact receipt trial1
richi artifact link demo --project service-example
richi artifact list --project service-example
richi artifact list --project service-example --general
richi artifact list --project service-example --general --count
richi artifact list --project service-example --task task:compare --tag latency
richi artifact suggest metr --project service-example --task task:compare
richi artifact tag demo --project service-example --add latency --expected-updated-at 2026-01-02T03:04:05Z
richi artifact show richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --section files
richi artifact diff richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/586022ee-aa64-4370-8544-d5bb292fb661 --project service-example
richi artifact cat richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md
richi artifact export richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md ./report-copy.md
richi artifact verify richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2
richi artifact backup --output ./richi-bundle
richi artifact restore ./richi-bundle
```

Create the first version with `--base 0`, `--title`, `--type`, and a registered project (`--project`, global `--project-path`, or a single-project `--task`). To publish the next version, pass the previous version's `version_uid` in `--base`, keep the same `--id` (omitting `--title` and `--type`, or keeping them unchanged), and choose a new `--request-id`. If a response is lost, retry with the original `--request-id` and identical inputs, or read `artifact receipt REQUEST_ID` if the local files are already gone. Directory publication reads files sequentially: finish writing all files for the run before calling `artifact put`, and leave the directory unchanged until the command returns. For a manifest path starting with a hyphen, pass `--uses ./-report.md FILE_URI` (stored as `-report.md`). When `--repo-project` and `--commit` record a measured Git commit, `artifact show` and `--section versions` return `repo_project` and the full `commit_oid`.

Publishing with `--task` records `produced` on the new version. A task can also record that it used an existing version via `artifact link` (see [Correct a task's use of a version](#correct-a-tasks-use-of-a-version)), while `artifact link ID --project PROJECT` makes the card visible in another project. Global `--project-path` also scopes `receipt`, `cat`, `export`, and single-target `verify`. Passing a version URI to `artifact export` writes the version's directory tree to a new path; passing a file URI writes that single file.

On Linux, choose a destination name distinct from Richi's managed paths. When a directory's name-comparison rules cannot be probed while both names are absent, Richi also reserves case-folded and Unicode-equivalent spellings of managed names. Publishing objects and installing a restored SQLite database require atomic non-overwriting placement (hard link or local exclusive rename); if the target volume supports neither, use another local volume.

<a id="short-links"></a>
## Short links to versions and files

To share or pass a compact reference to an exact version or file, copy its URI from `artifact put` or `artifact show` and run `artifact shorten` in the same writable schema-7 workspace. It registers or reuses a workspace-local alias in `short_uri` (usually 19 characters, starting with `ra:`). `artifact expand` returns the canonical `uri`.

```sh
richi artifact shorten richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md --project service-example
richi artifact expand ra:16PpOhEDADu0S3zb --project service-example
richi artifact cat ra:16PpOhEDADu0S3zb
```

Pass a version short link wherever an artifact command expects a version URI (`show`, `diff`, `verify`, `export`, `link --task`, `unlink`, `reinstate`), and pass a file short link wherever it expects a file URI (`cat`, `show`, `verify`, `export`, `put --uses`). For a binary file, the `read_more` export command from `artifact cat` preserves the short link you supplied.

Shortening the same URI again returns the same `short_uri`. Publishing a new version yields distinct short links, even for files with identical bytes. When scoped with `--project-path` (or `--project` where supported), artifact commands resolve a short link only when its card belongs to that project. In `put --uses`, a short link must belong to the published version's project; pass the full file URI for an intentional cross-project dependency.

Short links are stored in workspace SQLite and included in `artifact backup` snapshots. If you restore an older backup made before a link was created, run `artifact shorten` on the full URI again as long as that version or file exists in the restored snapshot.

### Cite artifacts in records and graph nodes

To cite an artifact in `sources` on an entry, entity, or edge (schema 6 or later), set `"type": "artifact"` and supply a full URI or short link in `"reference"`:

- **File source**: include `"sha256"` with the file's original catalog digest, for example `{"type": "artifact", "reference": "ra:16PpOhEDADu0S3zb", "sha256": "<64-hex>"}`.
- **Version source**: omit `"sha256"`.

When `--project-path` is set, any short link in a newly added source must belong to that project; pass the full URI for an intentional cross-project citation. New citations are saved as canonical `richi://artifact/...` URIs, expanding short links and normalizing lowercase percent escapes.

Unchanged existing citations keep their recorded spelling, including when retrying an earlier entry `event_id` after later edits. For multiple citations of the same path with unchanged non-`reference` fields (`label`, `measurements`, and the remaining source fields), Richi keeps each earlier occurrence's historical percent-escaped spelling at most once (even when `"reference"` is passed via a short link); changing any non-`reference` field on a citation normalizes its URI. To reorder distinct historical percent-escaped spellings, pass their full URIs in the desired order; replaying an `event_id` keeps the receipt's original order, and extra copies are normalized like new sources.

## Compare two published versions

Pass two version URIs (or version short links) of the same card to `artifact diff BEFORE_URI AFTER_URI`. It compares published catalog metadata in the given order without reading stored file bytes:

- `files` lists paths added, removed, or modified between the two versions (`change`: `"added"`, `"removed"`, or `"changed"`), with `sha256` and `size_bytes` under `before` and `after` on each side where the path exists. Unchanged paths are omitted, and a rename appears as `"removed"` plus `"added"`.
- `uses` lists added and removed `--uses` file dependencies by `source_path` and exact `target_uri`. When a report updates only its benchmark reference, `files` is empty and `uses` shows the removed and added target URIs; if both targets are visible in your project, read them with `artifact cat` to compare values. To inspect changes to task associations instead, read `artifact show --section task-history`.

Pass `--project PROJECT` or a checked `--project-path` to apply the same card visibility as `artifact show`. In `uses`, targets visible in the selected scope include `"sha256"`, whereas targets outside that project carry `"external_project": true` instead. `files` rows appear before `uses` rows within one shared `--limit` and `--max-chars` budget. While `has_more` is `true`, pass `next_after` to `--after` with the same ordered version pair and project scope.

## Browse the catalog

Open all project materials with `artifact list --project PROJECT`. Use `--general` for versions with no producing task in this project. A task using a general guide adds a second way to open the guide. If a task later produces v2, the General view can still return v1. A card explicitly linked to another project appears under that project's General view for versions without a local producing task.

Add `--count` to count all matching cards in the same view. With `--all-versions` it counts matching versions instead. The response gives the total and its unit. `--limit` affects pages only. Omit `--after` when requesting a total.

Use `--task TASK` to open a task's materials. Each card appears once, with its latest matching version. `version` and `matched_version_uri` identify that version, and `latest_version_uri` points to the card's current head. `roles` shows how the selected task participated in the matching version. Narrow by `--role produced` or `--role used` and use `--all-versions` for the matching history. In a project view, `external_project: true` marks a version published in another project. For a task shared across projects, `project_id` identifies the project when exactly one matches. If several match, it is `null`. The row contains all roles the task has in those matching projects for this version. Use `--project` to see them separately.

Use `artifact suggest PREFIX` to find words in titles, file names and tags across the selected view. It reads catalog metadata and returns up to eight choices by default. A file suggestion includes its relative path and exact `file_uri`, ready for `artifact cat` or `artifact export`. If the prefix contains a slash, it matches against the relative path, including files beyond the first page of the map tree. Two files named `metrics.json` in different directories have distinct paths and URIs. A prefix can start after a space, hyphen or underscore. A combining accent within a word keeps that word together. Prefix matching ignores soft hyphens, word joiners (U+2060) and script joining controls in both the name and the query. Prefix matching ignores case and treats Russian е and ё alike. To browse files in a specific older version, use `artifact show VERSION_URI --section files`. Use a tag suggestion's original label with `--tag`, which matches a whole, case-sensitive tag. `truncated: true` means some matches exceeded `--limit` or the JSON budget. Narrow the prefix, raise `--limit` for more choices, or raise `--max-chars` for longer paths and tags.

In the map, storage search also checks earlier versions in the selected project and task. When multiple matching versions contain the same path in a card, its suggestion opens the newest of those versions. In List, a card row opens the edition shown on its badge. To open a particular historical file, choose its path in a search suggestion or in Tree.

The **Storage** tab opens complete `.md` and `.markdown` files in the same Markdown viewer as the map and task cards. **Исходник** opens the source. **Копировать** copies the source in either view.

The viewer supports headings, emphasis, lists, quotes, code, tables and links. To show a code block, enclose it in triple backticks or leave a blank line and indent each line by four spaces. The viewer shows HTML as text and displays image descriptions without loading the images.

Storage recognizes the standard English and Russian checkpoint reports by their document structure. It preserves literal values in the generated measurement table and source list. If you edit the structure or publish only an excerpt, surround paths and formulas with backticks to keep their punctuation visible.

If a current decision summary starts with code, wrap the example in triple backticks. The Markdown export trims leading whitespace from the summary. Without fences the first line can lose its indentation, and link syntax in the example can become an active link.

Exported open steps put the summary, rationale and signature on one line. A dash inside any of them can look like a field separator. When the signature boundary is ambiguous, Storage shows that part literally to keep names and file paths intact. Open **Final report** on the task card to see each field with its original formatting.

Leave a blank line before the next paragraph or table. Inside a table, a plain line without pipes counts as a one-cell row and a row of dashes such as `| - | - |` counts as data. Keep the leading pipe in this example. Without it, `- | -` starts a list. If rows have different numbers of cells, the viewer shows the original table with a warning. Escape a pipe inside a cell as `\|`.

The preview reads up to 65,536 bytes. For longer files, Storage shows the raw prefix with a warning. The last line can cut through a number or link. Choose **Скачать полную версию** to download the verified file from that version. Browser downloads are limited to 64 MiB. For larger files, run `richi artifact export FILE_URI ./report-copy.md` with the exact file URI from that version and a new destination path.

Use HTTP(S), `ra:` or `richi://artifact/` destinations in Markdown links. HTTP(S) links open in a new tab. Only **Storage** resolves relative paths such as `data/results.csv` against the open file's version. A relative link with a query (`?...`) or fragment (`#...`) stays plain text. Storage checks artifact links against the current project filter. If it cannot verify the target, the document stays open.

Tags describe the card across its versions and projects. Before editing, read its `updated_at` from `artifact list` or `entity get artifact:ID` and substitute that timestamp in the example above. Use `--add TAG` and `--remove TAG` as often as needed. When there is a conflicting edit, reread the card before retrying. Changing tags records a card revision and preserves all file URIs. When a list row or tag receipt marks `tags_truncated`, follow `read_more` for the complete tag set.

For file dependencies across a whole version, use its URI with `--section outgoing` (sources) or `--section incoming` (dependents). Each link includes its local file path and the exact URI of the related file. Use a file URI with the same section to restrict the result to that file.

To see which tasks produced or used a particular version, pass its version URI to `artifact show` with `--section tasks`. Pass `--project PROJECT` or a checked project path to see only that project's associations. With neither selector, the response covers the bound workspace. Follow `next_after` with `--after` for more.

<a id="correct-a-tasks-use-of-a-version"></a>
## Correct a task’s use of a version

To record that a task used a version, pass that version's exact URI (or version short link) with `--project`, `--task`, and `--role used` to `artifact link` (a file URI or file short link is rejected). If a task was linked to the wrong benchmark run, call `artifact show VERSION_URI --section tasks` first. Read `generation` from the top of the response and `revision` from the task's `used` row (an initial link starts at revision `0`), then pass both values from that same read to `unlink` with a `--reason` of 1–300 characters. `unlink` and `reinstate` accept `--project PROJECT` or a checked `--project-path`. Replace the sample generation UUID and revision below with your values.

```sh
richi artifact link richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --task task:compare --role used
richi artifact show richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --section tasks
richi artifact unlink richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --task task:compare --role used --expected-revision 0 --expected-generation 8207afe6-b895-4fa8-b7c1-253c9d826482 --reason "Wrong benchmark run"
richi artifact show richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --section task-history
richi artifact reinstate richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --task task:compare --role used --expected-revision 1 --expected-generation 8207afe6-b895-4fa8-b7c1-253c9d826482 --reason "Source verified"
```

After withdrawal, the task catalog, suggestions, and graph reflect only active roles, while any report that cited the file via `--uses` still opens that exact file. A producing task, another version, or the same task in another project keeps its own association. Open `--section task-history` in the selected project to inspect the initial link and each correction's revision, reason, and timestamp; continue with its own `next_after` cursor.

If the response to `unlink` or `reinstate` was lost, retry the exact command with the original generation, revision, and reason: while that correction remains the latest event for the link, Richi replays its original receipt (including after a restore that preserved the event). Before making a new correction after a restore, read `show --section task-history` for the current `generation` and latest `revision`. On `revision_conflict`, inspect the intervening history before retrying. Calling `artifact link` on a withdrawn use returns `link_revoked`; use `reinstate` to record why the task uses the version again.

## Object compression

A file URI, `sha256` digest, and manifest `size_bytes` always describe the original uncompressed file. Each distinct SHA-256 is stored once per workspace across paths and versions. When `artifact put` or `artifact restore` writes a missing artifact object between 1 KiB and 256 MiB, Richi compresses it with `bzip2` level 9 and keeps the compressed stream only when it saves both at least 64 bytes and at least 2% of the original size; otherwise it stores raw bytes. Every stored object decodes independently, and `cat`, `export`, and `verify` check the original digest and byte length.

If Python lacks the optional `bz2` module, catalog queries and raw objects remain available: Richi writes new objects raw and can restore a format-1 bundle into raw objects. Operations that must compress (`artifact repack` without `--raw`) or read an existing compressed object fail with `codec_unavailable`; rerun them with a Python build that includes `bz2`. `artifact verify` counts compressed objects it could not decode under `codec_unavailable` and sets `complete: false`.

Already-stored objects keep their current format until you run `artifact repack` on a schema-7 workspace. Like `artifact backup`, `restore`, and whole-workspace `verify`, `repack` is workspace-wide (omit `--project-path`):

```sh
richi artifact repack
richi artifact repack --raw
```

- `richi artifact repack` verifies reachable objects and compresses raw ones that meet the savings threshold.
- `richi artifact repack --raw` verifies reachable objects and digest-addressed orphan files (left on disk if a publication stopped before committing to SQLite), expanding compressed ones to raw bytes so an older Richi release can read and reuse them. Stop new publications and run `--raw` on a `bz2`-capable runtime before switching to a raw-only runtime.

Both commands return `checked`, `rewritten`, `before_bytes`, and `after_bytes`; `--raw` includes orphans in those totals and reports `orphans_checked` and `orphans_rewritten` separately. Keep free temporary space for at least the largest object being rewritten, especially during `--raw`. Repack uses a single scratch file, removes any leftover scratch candidate from an interrupted run without touching active publication staging, and can be rerun to finish after an interruption. Any corrupt object stops `repack` with `integrity_error` and leaves the stored file untouched.

`artifact backup` writes verified raw bytes into the bundle (as do Git worktree snapshots), so any compatible reader of bundle format 1 can restore it regardless of how the source store encoded objects. In `artifact verify`, `unique_bytes` sums original sizes once per checked digest, `stored_bytes` sums on-disk file lengths of those reachable objects, and `compressed_objects` counts how many are stored compressed; SQLite files and filesystem block allocation are separate.

## Recovery

A full `artifact restore` starts a new generation. If only SQLite was lost and the independent registration and object files survive, Richi can also restore a SQLite snapshot to its vacant registered database path with `backup --output`. This recovery starts a new generation too. A snapshot at an ordinary path keeps its original generation. Copying that file into place outside Richi also copies the old generation, so use the Richi recovery commands when agents may retry earlier operations. [SQLite recovery procedure](../../../docs/UPDATES.md#forward-only)

On Linux, if the database is missing and restore asks for its registered spelling, use the exact `database` path from `artifact-stores.json`, including capitalization. A directory can contain two independent stores whose names differ only in case.

For a named workspace in a clean destination profile, run `richi workspace create NAME` before restoring its configuration. This records the name in `workspaces.json` for `-w NAME`. Leave the database uninitialized until the bundle is restored.

When moving to another home directory, edit the outer JSON key for the registration as well as its fields. For a configured workspace, replace `config:/old/profile/config.json` with `config:/new/profile/config.json` using the absolute path to the restored config. For a database selected directly, replace `database:/old/data/memory.sqlite3` with `database:/new/data/memory.sqlite3` using the absolute destination database path. Update `database` and `data_dir` inside the same record to match the new configuration. Preserve its `uuid`, its active state and all unrelated registrations. Remove the old key when renaming it. Perform the move with Richi stopped.

Before migrating a registered schema 6 or 7 store to schema 8, create a full bundle with `artifact backup` and save the matching configuration and `artifact-stores.json` registration alongside it. To return to an earlier schema later, restore that bundle into an empty registered destination with the matching runtime; on a fresh restore the schema-8 runtime upgrades its staged database copy to schema 8. After migrating, take a new `artifact backup` on the upgraded schema to capture subsequent task-use corrections and short links.

Unlike a SQLite-only `backup`, an `artifact backup` bundle contains the workspace database, all reachable artifact objects (including versions referenced by scenario steps on schema 8), Git worktree snapshots referenced by entries or their history, and `manifest.json`. A standalone `sources capture --worktree` creates a snapshot before any entry references it—attach it to an entry before `artifact backup` or back up its snapshot bytes separately. Also save the workspace configuration and the private `artifact-stores.json` (kept next to `workspaces.json`, mode `0600`, one registration per UUID) separately.

In a clean offline profile, restore the config and registration entry with its original `uuid` and map `database` and `data_dir` to the empty destination paths before running `artifact restore`. Restore refuses to overwrite an existing database or SQLite sidecars (`-wal`, `-shm`, `-journal`). Re-run `artifact restore` with the same bundle to finish an interrupted attempt, or from a terminal use `--resume-pending ATTEMPT_UUID` after database installation or `--abort-pending ATTEMPT_UUID` before database installation (replaying an already completed restore returns a receipt for that attempt). Afterward, run `richi check` and read a known file URI and entry to verify the recovered store.

<a id="pending-legacy-copy"></a>
### Recovering an interrupted first migration from a replacement file

If the first migration stopped after making its backup, retry with the original
database file whenever available. A verified copy restored at the same path has
a different file identity. A pending registration then returns `workspace_mismatch`.

Only the workspace owner may abandon this first reservation. Confirm that the
store was never activated, that `data_dir/artifacts/stores/<reserved UUID>/`
contains no published objects, and that there are no artifact URIs to preserve.
If any condition is uncertain, recover the original registration and its
matching database or artifact bundle.

1. Stop all Richi processes in this user profile. Keep private copies of the
   workspace config (if present), the entire `artifact-stores.json` beside `workspaces.json`,
   and the verified pre-migration backup. Keep any displaced database together
   with its SQLite sidecars.
2. Check the restored file offline. `PRAGMA user_version` must be between 1 and 5.
   `SELECT value FROM metadata WHERE key='artifact_store_uuid'` must return no
   rows. Verify a known workspace record against the pre-migration backup. Close
   the database before editing the registry.
3. In the registry, match the selected config key (or explicit database key),
   absolute `database` and `data_dir`, the reserved `uuid` and `state: pending`.
   Remove only that exact reservation. Preserve every other entry and save the
   JSON to a temporary file in the same directory with mode 0600, then rename
   it over the registry. Keep the reserved UUID in the saved registry copy
   and leave the object directories in place.
4. Run `richi migrate` for the same workspace. It assigns a fresh UUID. Verify
   the new active registration, run `richi check`, and read the known record.
