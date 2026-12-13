# Task checkpoints

English | [Русский](CHECKPOINTS.ru.md)

Before planning the next stage, find out what was tried, who decided what and
which conditions could change the decision. A checkpoint records one stage or
decision on one topic. Each topic has a current checkpoint and its own history.

## Resume a task

Follow [workspace and project checks](../SKILL.md) first. These examples assume
a fictional project `demo` and an existing task `task:EXAMPLE-17` in that project.
Use the exact task ID from `entry get`, without adding `entry:`. A task can be
on or off the board. Select one registered project with `--project ID` or global
`--project-path PATH`. For repository work, keep the path on every call.

```sh
richi --project-path . brief EXAMPLE-17 --project demo --for-planning
richi --project-path . entry get task:EXAMPLE-17
richi --project-path . checkpoint list task:EXAMPLE-17 --project demo
richi --project-path . checkpoint list task:EXAMPLE-17 --topic batch-size --history --limit 10 --offset 0
```

For an exact task or issue match in the project, `brief` and `recall` can show
the decision, reason and first source if space permits. Tasks created by
`tracker add` start as hypotheses. Add `--include-hypotheses` to see these
in a brief while they are unconfirmed. Read the full checkpoints with
`checkpoint list` even if the preview is missing. It returns `items` newest first,
one per topic by default. `--history` includes prior revisions and `--topic`
selects an exact topic. The default `--limit` is 20 (1–100). While `has_more`
is true, pass `next_offset` as the next zero-based `--offset`.

On the project page, open the task and find **Task decisions**. Choose
**Latest by topic** or **Full history**. Follow **Topic history** to see only
revisions of one decision. Expand **Sources and links** to see
the evidence and dependencies. For a shared task, select the project first.

Check `current`, `needs_recheck`, `recheck_reasons` and the cited evidence before
using a result. Compare it with the current code, issue and target environment.
A recorded next step or decision alone grants no permission to act.
Closing a task preserves the history. Once a task has checkpoints in a project,
keep its kind and that project on the task. Marking the task as superseded
flags its checkpoints for review.

## Record a decision or attempt

When workspace writes are authorized, append a checkpoint at a meaningful
change of stage, decision, pause, failure or completion. Keep the same `topic`
for revisions. Separate what the agent proposed from what the owner explicitly
decided. A planned test has no measured outcome yet. For an interrupted attempt,
record where it stopped and what remains unknown.

Suppose the owner declined batches of 50 after a trial with two workers.
The decision applies to that configuration. For a new topic, save this
example as `checkpoint.json` in a synthetic workspace.

```json
{
  "id": "batch-1",
  "base": null,
  "topic": "batch-size",
  "stage": "trial review",
  "status": "rejected",
  "summary": "Keep batches of 50 out of the two-worker rollout.",
  "why": "The trial exceeded the 200 ms p95 latency target.",
  "by": "service owner",
  "conditions": {"rows": "50", "workers": "2"},
  "sources": [
    {"reference": "https://example.invalid/reviews/17", "locator": "Owner decision, comment 4"},
    {"reference": "https://example.invalid/trials/17", "locator": "Latency, row 2",
     "measurements": [{"metric": "p95 latency", "value": "230", "unit": "ms", "sample": "1000 requests"}]}
  ],
  "revisit_when": "Worker count changes.",
  "next_step": "Check the target worker count."
}
```

```sh
richi --project-path . checkpoint put task:EXAMPLE-17 --project demo --json checkpoint.json
richi --project-path . checkpoint list task:EXAMPLE-17 --project demo --topic batch-size
```

Pass a UTF-8 JSON object or an array of 1–1000 objects with distinct IDs.
Richi saves the batch in one transaction. Use `--json -` for stdin.
Each checkpoint is limited to 6000 compact JSON characters. Keep detailed reports
in [artifacts](ARTIFACTS.md) and cite the exact version or file.

| Required field | What to supply |
|---|---|
| `id`, `base` | Choose a new ID unique within this task and project. Use `null` for a new topic. To revise one, set `base` to its current checkpoint ID. |
| `topic`, `stage` | A stable key for the question or trial and a short description of this stage. |
| `status` | Use `proposed` for a suggestion, `accepted` or `rejected` for an explicit decision, `in_progress` for work underway, `done` for a completed step, `inconclusive` for insufficient evidence or `invalid` for an unusable attempt. |
| `summary`, `why` | State the decision or observation, its scope and the reason. Keep an untested explanation open. |
| `by` | Name the proposer, decision maker or observer as appropriate. Attribute a decision to the user only with their explicit statement. |
| `sources` | Supply at least one [entry source object](ENTRY_WRITE.md). Cite the decision and supporting evidence with a precise `locator` where possible. Cite an artifact from the same project with `type: artifact` and include `sha256` for a file. |

Optional fields carry context forward. Use nonempty string keys and values
in `conditions`. Keys cannot contain `=` or control characters.
Set `experiment` to an existing experiment entry ID in this
project. A source of the form `entry:<id>` must also belong to this project.
Use `depends_on` for an array of current checkpoint IDs from other topics of
this task in this project. A change to a cited entry or a dependency can flag
dependent conclusions for recheck, including through intermediate checkpoints.
Include `next_step`, `revisit_when` and, on a retry, `reopen_reason` explaining
what warrants another attempt. The 6000-character limit also applies after
short artifact links expand. Working-tree Git sources need their original
snapshot in this workspace so the history can be backed up.

Read each receipt in `results` (`id`, `topic`, `status`, `created_at`). A new
checkpoint returns `created`. After a lost reply, the same ID and identical input
return `replayed` without appending another revision. Reusing an ID with changed
content fails. On a base conflict, reread the current checkpoint and reconcile
the evidence. For a new revision, supply the whole checkpoint with its new ID,
preserving relevant conditions, sources and dependencies.
Omit the read-only fields `current`, `created_at`, `task_updated_at`,
`evidence_revisions`, `needs_recheck` and `recheck_reasons`.

## Check before repeating work

Pass one `--condition KEY=VALUE` per key in the proposed configuration.

```sh
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=2
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=4
```

The first call matches both conditions and returns `reuse`. The second returns
`compare_changes` and reports
`"workers": {"previous": "2", "proposed": "4"}` in `changes`. Keys and string
values must match exactly. A missing value on either side appears as `null`.
Read the returned `checkpoint` and treat `action` as advice. The check neither
writes memory nor starts a run.

| `action` | How to proceed |
|---|---|
| `no_record` | The topic has no checkpoint (`checkpoint` is `null`). Search related evidence before starting. |
| `review` | Read the evidence and resolve missing conditions, open questions or recheck reasons. |
| `compare_changes` | Determine which differences could affect the result. A new condition alone proves nothing about the outcome. |
| `resume` | Inspect progress and pick up the unfinished step. |
| `repeat_invalid` | Identify and correct the flaw before considering a rerun. |
| `reuse` | Reuse the supported finding within its limits. A previous rejection still counts as a rejection. |

If a new trial is warranted, explain why in `reopen_reason`, use a fresh `id` and
set `base` to `"batch-1"` if it is still current. Record the proposal before the
trial and the actual outcome separately. Update the task's [decision card](ENTRY_WRITE.md)
when its current decision changes. [Tracker history](TRACKER.md) records board actions.
