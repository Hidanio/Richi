# Temporary files and Git worktrees from experiments

English | [Русский](CLEANUP.ru.md)

Use `richi cleanup` for benchmarks, comparisons and other experiments that create local temporary files or linked Git worktrees. It works in the selected workspace with or without a tracker task. When working in a registered project, pass the same global `--project-path` on each command.

## Start and record the paths

```sh
richi --project-path . cleanup start
```

Keep the returned `experiment` ID and `scratch_dir` for this run. Create a separately named child for each working set, for example `baseline` and `candidate`, or each linked worktree. Richi discovers the immediate children of this directory for the report. Keep `scratch_dir` for disposable execution files only (temporary environments, scratch databases, intermediate logs). When writes are authorized on schema 7+, publish the final report, reusable measurement files and unique evidence (including subagent reports worth keeping) to a registered project in the bound workspace with `richi artifact put PATH --id ID --base 0 --request-id REQUEST_ID --title TITLE --type TYPE --project ID` (or associate the registered project via global `--project-path PATH` or a single-project `--task TASK`; for a new revision pass `--base REF` without changing `--title` or `--type`) and link them to the task or entry before proposing scratch removal; if the user also asked for a repository file, write that tracked file explicitly rather than leaving deliverables only in agent-private folders or `scratch_dir`.

Register paths that you create elsewhere for the experiment as soon as they exist. Substitute the experiment ID and the actual absolute paths in these examples.

```sh
richi --project-path . cleanup track EXPERIMENT /tmp/demo-benchmark --kind temp
richi --project-path . cleanup track EXPERIMENT /tmp/demo-worktree --kind worktree
```

An external temporary path appears in the inventory for review. Automatic removal of temporary data is limited to the experiment's scratch directory. An external linked worktree can be eligible after Richi checks it against its Git registration. Tracking a linked worktree writes a private experiment marker in its individual Git administration directory. Worktrees claimed by several experiments require manual review, including across Richi workspaces.

## Report when the experiment finishes or stops

```sh
richi --project-path . cleanup report EXPERIMENT
```

When completing a tracker task, pass `--experiment EXPERIMENT` to `richi tracker finish` instead. It builds the report before completing the claim and includes it as `cleanup_report` in the response. A failure to build the first report leaves the claim open. Repeating a completed request returns its saved review. If the experiment can no longer be inspected, the CLI includes the reason in `cleanup_report_error`. See the [tracker example](TRACKER.md).

Before your final response, show the user the paths, sizes, statuses and reasons, including what would be lost and where the final results are stored. Each row counts allocated filesystem blocks at inspection time, counting hard-linked files once within that row. Links outside the row and shared clone blocks can reduce the space recovered.

A `ready` row has passed local checks. Check separately whether people or processes still use it, whether a pull request or unfinished task needs it, and whether the saved outputs suffice to resume the work. Leave paths with uncertain ownership or unique results for review.

## Apply the user's exact selection

After the user has explicitly approved individual rows, use the matching `proposal` from the report. Pass one exact path per approved row. The example removes one approved linked worktree.

```sh
richi --project-path . cleanup apply EXPERIMENT --proposal TOKEN --path /tmp/demo-worktree
```

Repeat `--path` for additional approved rows. If the proposal is stale, show a fresh report and obtain approval for the current rows. Verify the result and communicate any paths that still need attention. Closing a task or merging a PR grants no permission to delete its files.

To receive disk-space alerts for this workspace, see [Sanitizer in the map](SANITIZER.md#map-sanitizer).
