# Workspace artifacts

English | [Русский](ARTIFACTS.ru.md)

Use the installed CLI in the bound workspace. Read `richi help artifact` for the command tree. A source directory is a set of ordinary files. A report can refer to a particular JSON from an earlier benchmark with `--uses report.md FILE_URI`. A directory with multiple files may declare its default file with `--entry-path`. A versioned URI includes the workspace UUID and the immutable publication UUID. Take these values from the JSON response. The addresses below are synthetic examples.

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

Create with `--base 0`. For an update use the previous receipt's version_uid, retain the artifact ID, and choose a fresh request ID. Reuse the original request key and identical input when retrying. If the files are gone, use the receipt. Task-scoped publication records which version the task produced. A task can separately use an existing version. Project scoping also applies to receipt and file reads. A version URI exports the entire directory to a new destination. A file URI exports exact bytes.

For a manifest path starting with a hyphen, pass `--uses ./-report.md FILE_URI`. The stored name is `-report.md`. When a publication records a measured Git commit, `artifact show` and its `--section versions` rows expose `repo_project` and the full `commit_oid`.

On Linux, choose a new destination name that is distinct from Richi's managed paths. If both names are still absent and Richi cannot determine how the directory compares names, it also reserves case and Unicode-equivalent spellings of a managed name.

A directory publication reads files in sequence. Finish writing the report, benchmark JSON and other files for one run before calling `artifact put`. Keep that directory stable until the command returns.

Publishing files and restoring SQLite require an atomic operation that refuses an existing destination. Richi uses a hard link where possible and can use exclusive rename on local volumes that support it. If the volume supports neither, choose another destination. After an interrupted restore, use the attempt UUID to resume or, before SQLite is installed, to cancel.

<a id="short-links"></a>
## Short links to versions and files

To share a published version or a file with a long path, copy its exact URI from `artifact show` or the publication receipt. Run `artifact shorten` in the same workspace and copy the returned `short_uri`. For example, these commands shorten the sample report file's URI and expand its short link back to the full `uri`.

```sh
richi artifact shorten richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md --project service-example
richi artifact expand ra:16PpOhEDADu0S3zb --project service-example
richi artifact cat ra:16PpOhEDADu0S3zb
```

A short link usually contains 19 characters including `ra:`. You can pass it wherever an artifact command takes a version or file URI, including a file dependency in `put --uses`. Shortening the same URI again returns the same link. A new publication gets its own links, even for files with identical bytes. To open a link from a checkout, use the global `--project-path` option. Project visibility applies to both forms.

Creating a link requires a writable schema 7 workspace. In `put --uses`, a short dependency link must be visible in the published version’s project; pass the full target URI for an intentional cross-project dependency. Artifact sources in entries, entities and edges require `"type": "artifact"`, and file sources also require the original `"sha256"` (for example, `{"type": "artifact", "reference": "ra:16PpOhEDADu0S3zb", "sha256": "<64-hex>"}`); when `--project-path` is set, short source links must be visible in that project, while an intentional cross-project citation can use the full URI. New artifact sources store the canonical URI, whether the input is a short link or a full URI with lowercase percent escapes. Existing citations keep their original spelling, including when you retry an earlier entry event after a later edit. When editing several citations of the same file, Richi matches their labels, measurements and other source fields. Each earlier occurrence can preserve its spelling once. To reorder distinct historical spellings, pass their full URIs in the intended order. Replaying a delivery uses its original order. Additional copies follow the rules for new sources. For a binary file, the export hint from `artifact cat` keeps the short link you supplied.

The workspace database stores each requested link. A workspace backup preserves the links registered in its snapshot. If you restore an older backup and it contains the version or file, run `artifact shorten` on its full URI and use the returned link.

## Compare two published versions

Pass the earlier and later version URIs of one card to `artifact diff`. The `files` array lists added, removed and changed paths with their SHA-256 and size in bytes on each available side. A rename appears as a removal and an addition. The `uses` array lists added and removed dependencies by source path and exact target file URI. A report can have an empty `files` array and two `uses` changes when it cites a new benchmark version. If both targets are visible in your project, open their URIs with `artifact cat` to compare the measured values. To inspect corrections to a task's use of the version, open the `task-history` section of `artifact show`.

The comparison reads published metadata. Pass `--project PROJECT` or a checked `--project-path` to use the same visibility as `artifact show`. An outgoing target outside that project carries its URI and `external_project: true`. Files come first, then dependencies. Both arrays share `--limit` and `--max-chars`. While `has_more` is true, pass `next_after` to `--after` with the same ordered version pair and project scope.

## Browse the catalog

Open all project materials with `artifact list --project PROJECT`. Use `--general` for versions with no producing task in this project. A task using a general guide adds a second way to open the guide. If a task later produces v2, the General view can still return v1. A card explicitly linked to another project appears under that project's General view for versions without a local producing task.

Add `--count` to count all matching cards in the same view. With `--all-versions` it counts matching versions instead. The response gives the total and its unit. `--limit` affects pages only. Omit `--after` when requesting a total.

Use `--task TASK` to open a task's materials. Each card appears once, with its latest matching version. `version` and `matched_version_uri` identify that version, and `latest_version_uri` points to the card's current head. `roles` shows how the selected task participated in the matching version. Narrow by `--role produced` or `--role used` and use `--all-versions` for the matching history. In a project view, `external_project: true` marks a version published in another project. For a task shared across projects, `project_id` identifies the project when exactly one matches. If several match, it is `null`. The row contains all roles the task has in those matching projects for this version. Use `--project` to see them separately.

Use `artifact suggest PREFIX` to find words in titles, file names and tags across the selected view. It reads catalog metadata and returns up to eight choices by default. A file suggestion includes its relative path and exact `file_uri`, ready for `artifact cat` or `artifact export`. Two files named `metrics.json` in different directories have distinct paths and URIs. A prefix can start after a space, hyphen or underscore. A combining accent within a word keeps that word together. Prefix matching ignores soft hyphens, word joiners (U+2060) and script joining controls in both the name and the query. Prefix matching ignores case and treats Russian е and ё alike. To browse files in a specific older version, use `artifact show VERSION_URI --section files`. Use a tag suggestion's original label with `--tag`, which matches a whole, case-sensitive tag. `truncated: true` means some matches exceeded `--limit` or the JSON budget. Narrow the prefix, raise `--limit` for more choices, or raise `--max-chars` for longer paths and tags.

Tags describe the card across its versions and projects. Before editing, read its `updated_at` from `artifact list` or `entity get artifact:ID` and substitute that timestamp in the example above. Use `--add TAG` and `--remove TAG` as often as needed. When there is a conflicting edit, reread the card before retrying. Changing tags records a card revision and preserves all file URIs. When a list row or tag receipt marks `tags_truncated`, follow `read_more` for the complete tag set.

To see which tasks produced or used a particular version, pass its version URI to `artifact show` with `--section tasks`. Pass `--project PROJECT` or a checked project path to see only that project's associations. With neither selector, the response covers the bound workspace. Follow `next_after` with `--after` for more.

## Correct a task’s use of a version

If a task was linked to the wrong benchmark run, call `show --section tasks` on that version. Take `generation` from the top of the response and `revision` from the task’s `used` row. Pass both values from that same read to `unlink`. The original link starts at revision 0. Replace the sample generation UUID and revision below with your values. Use the exact version URI, task and project, or select the project through a checked `--project-path`. Give a reason of 1–300 characters.

```sh
richi artifact link richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --task task:compare --role used
richi artifact show richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --section tasks
richi artifact unlink richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --task task:compare --role used --expected-revision 0 --expected-generation 8207afe6-b895-4fa8-b7c1-253c9d826482 --reason "Wrong benchmark run"
richi artifact show richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --section task-history
richi artifact reinstate richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --task task:compare --role used --expected-revision 1 --expected-generation 8207afe6-b895-4fa8-b7c1-253c9d826482 --reason "Source verified"
```

After withdrawal the task catalog, its suggestions and the graph reflect the remaining active roles. The report still opens the exact JSON it cited. A producing task, another version or the same task in a second project keeps its own association. Read `task-history` in the selected project for the initial link, subsequent revisions, reasons and times. Use its own `next_after` value to continue.

If the response was lost, retry the same command with its original generation, revision and reason. When the latest event is that correction, Richi returns its original receipt, including after a restore that retained the event. Before making a new correction after restore, read `show --section task-history` and use the generation from that response and the latest revision for the task. On `revision_conflict`, review the intervening history before deciding whether to proceed. An ordinary `link` to a withdrawn use returns `link_revoked`. Use `reinstate` to record why the task should use the version again.

## Object compression

A file URI, SHA-256 digest and manifest size always describe the original file. Each distinct file is stored once per workspace across paths and versions. On publication or fresh restore, Richi tries bzip2 level 9 on objects of at least 1 KiB within the publication size limit. It keeps one compressed stream only if it saves at least 64 bytes and 2% of the original size. Other objects remain raw. Every stored object can be read independently. Preview, export and verification check the original digest and length.

On a Python installation without the optional `bz2` module, catalog reads and raw objects remain available. Richi writes new objects in raw form and can restore a clean workspace from a format 1 bundle. If an operation needs compression or encounters an existing compressed object, retry with a Python installation that includes `bz2`. The error code is `codec_unavailable`. Verification counts the objects it could not decode and returns `complete: false`.

Existing objects keep their representation until explicit maintenance on a schema 7 workspace. Run the following in the workspace to compress existing reachable files. To switch to a runtime that only reads raw objects, stop new publications and run the second command with the newer runtime before switching. Each command verifies the reachable objects and reports stored lengths before and after. An interruption can leave a mix of raw and compressed objects; rerun the same command to finish. Reserve temporary space for the largest object being processed, particularly when expanding to raw. After a process interruption, the next repack discards its unfinished candidate before writing another. Staged publications retain their own files.

```sh
richi artifact repack
richi artifact repack --raw
```

An interrupted publication can leave an object on disk before its catalog entry commits. The raw option also verifies these objects and expands compressed ones so an older writer can reuse them. The totals include them, and `orphans_checked` and `orphans_rewritten` give their counts. A damaged object stops the operation and keeps its original bytes.

A full `artifact backup` contains the verified original bytes, so compatible readers of that bundle format can restore it independently of the live codec. Git evidence snapshots always contain original bytes. In `artifact verify`, `unique_bytes` sums original lengths once per checked digest, `stored_bytes` sums their actual file lengths and `compressed_objects` counts those stored compressed. Filesystem allocation and SQLite are separate.

## Recovery

A full `artifact restore` starts a new generation. If only SQLite was lost and the independent registration and object files survive, Richi can also restore a SQLite snapshot to its vacant registered database path with `backup --output`. This recovery starts a new generation too. A snapshot at an ordinary path keeps its original generation. Copying that file into place outside Richi also copies the old generation, so use the Richi recovery commands when agents may retry earlier operations. [SQLite recovery procedure](../../../docs/UPDATES.md#forward-only)

On Linux, if the database is missing and restore asks for its registered spelling, use the exact `database` path from `artifact-stores.json`, including capitalization. A directory can contain two independent stores whose names differ only in case.

For a named workspace in a clean destination profile, run `richi workspace create NAME` before restoring its configuration. This records the name in `workspaces.json` for `-w NAME`. Leave the database uninitialized until the bundle is restored.

When moving to another home directory, edit the outer JSON key for the registration as well as its fields. For a configured workspace, replace `config:/old/profile/config.json` with `config:/new/profile/config.json` using the absolute path to the restored config. For a database selected directly, replace `database:/old/data/memory.sqlite3` with `database:/new/data/memory.sqlite3` using the absolute destination database path. Update `database` and `data_dir` inside the same record to match the new configuration. Preserve its `uuid`, its active state and all unrelated registrations. Remove the old key when renaming it. Perform the move with Richi stopped.

Before migrating a registered schema 6 store to schema 7, create a full bundle with `artifact backup` and preserve the matching registration and configuration. Restore the bundle with the schema-6 runtime in an empty registered destination to return to schema 6. On a fresh restore the schema-7 runtime upgrades its staged copy to schema 7. To preserve subsequent corrections, take a new full backup on schema 7. A replay receipt for an already completed restore describes that earlier attempt. Use `check` and read a known URI to verify the current store. A flat database backup contains SQLite only. An artifact backup includes the workspace database, all reachable artifact versions, Git snapshots referenced by entries or their history, and a manifest. A standalone `sources capture --worktree` can produce a snapshot before an entry references it. Attach it to an entry before backup or save the returned snapshot bytes separately. Keep the independent registration and workspace config separately. The owner should preserve the private `artifact-stores.json` next to `workspaces.json`. In a clean offline profile restore the matching config and its registration entry, preserve its UUID, and map the database and data_dir fields to the empty destination. Keep registry and config owner-only (0600). Keep a single registration for each UUID. Restore checks the database path and all SQLite sidecars and refuses to replace a live store. Re-run the same bundle to finish an interrupted restore. Terminal maintenance supports `--resume-pending ATTEMPT_UUID` after installation and `--abort-pending ATTEMPT_UUID` before installation. After restoration, read a known historical file URI and a known entry.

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
