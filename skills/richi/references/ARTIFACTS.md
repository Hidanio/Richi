# Workspace artifacts

English | [Русский](ARTIFACTS.ru.md)

Use the installed CLI in the bound workspace. Read `richi help artifact` for the command tree. A source directory is a set of ordinary files. A report can refer to a particular JSON from an earlier benchmark with `--uses report.md FILE_URI`. A directory with multiple files may declare its default file with `--entry-path`. A versioned URI includes the workspace UUID and the immutable publication UUID. Take these values from the JSON response. The addresses below are synthetic examples.

```sh
richi artifact put ./report.md --id demo --base 0 --type report --title Report --project service-example --request-id trial1
richi artifact receipt trial1
richi artifact link demo --project service-example
richi artifact list --project service-example
richi artifact show richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --section files
richi artifact cat richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md
richi artifact export richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md ./report-copy.md
richi artifact verify richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2
richi artifact backup --output ./richi-bundle
richi artifact restore ./richi-bundle
```

Create with `--base 0`. For an update use the previous receipt's version_uid, retain the artifact ID, and choose a fresh request ID. Reuse the original request key and identical input when retrying. If the files are gone, use the receipt. Task-scoped publication records which version the task produced. A task can separately use an existing version. Project scoping also applies to receipt and file reads. A version URI exports the entire directory to a new destination. A file URI exports exact bytes.

## Recovery

Before upgrading an older workspace, use the explicit migrate command. A flat database backup contains SQLite only. An artifact backup includes the workspace database, all reachable object versions, captured Git bytes and a manifest. Keep the independent registration and workspace config separately. The owner should preserve the private `artifact-stores.json` next to `workspaces.json`. In a clean offline profile restore the matching config and its registration entry, preserve its UUID, and map the database and data_dir fields to the empty destination. Keep registry and config owner-only (0600). Keep a single registration for each UUID. Restore checks the database path and all SQLite sidecars and refuses to replace a live store. Re-run the same bundle to finish an interrupted restore. Terminal maintenance supports `--resume-pending ATTEMPT_UUID` after installation and `--abort-pending ATTEMPT_UUID` before installation. After restoration, read a known historical file URI and a known entry.
