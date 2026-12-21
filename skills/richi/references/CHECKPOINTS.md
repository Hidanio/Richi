# Task checkpoints

English | [Русский](CHECKPOINTS.ru.md)

Before planning the next stage, find out what was tried, who decided what and
which conditions could change the decision. A checkpoint records one stage or
decision on one topic. Each topic has a current checkpoint and its own history.

Use a checkpoint-aware release for backups and integrity checks after the first
checkpoint. Older releases can omit Git snapshots referenced only by checkpoints
from a backup or flag a rebuilt search index as invalid. Take a full backup
before switching runtimes.

## Ordinary chat events

A reminder asks you to review a result. It never saves a checkpoint. Respect
read-only requests even if the client sends an event. Never rerun a trial to
trigger a reminder. If the hook stays quiet, still record important decisions
and failed attempts when authorized.

### Respond to a reminder

Use the [bound chat and checked project path](WORKSPACES.md) on every call,
including commands in hints. In Cursor always insert the exact
`--chat cursor:<id>` from this conversation's `sessionStart` after `richi`.
Wait for that ID if it is missing. For other clients see the table below.

1. With one confirmed assignment, check `checkpoint_reminder` in project
   rules and read the journal with `checkpoint list` or `checkpoint resume`
   before retrying work. A running scenario, several assignments or an
   uncertain claim can suppress the hook.
2. If the result changes the next step, save an authorized checkpoint on
   the selected task. Without a task, leave a short handoff in your reply
   when useful. Never invent a task or save the transcript.
3. For an existing decision or an unchanged result, choose **one** of the
   commands below. Replace `c1` with the current checkpoint ID for its
   topic on the chat's single confirmed assignment. It must have
   `needs_recheck: false`. A short `--skip` reason also works without a task.
   Both dismiss the review. Task and scenario requirements still apply.

```sh
richi --project-path . checkpoint hook --covered c1
richi --project-path . checkpoint hook --skip "No new evidence"
```

Richi detects the agent when the chat and environment identify it
unambiguously. Otherwise add `--agent ID` after `checkpoint hook` using
the current client's ID. A mismatched ID can reject a dismissal or silently
drop an event. Never borrow another chat's ID.

### Built-in clients

| Client and agent ID | Chat identity | When a hint can arrive |
| --- | --- | --- |
| Claude Code · `claude` | `RICHI_CHAT_ID` or the exact `--chat claude:<id>` from the startup hook | A direct Bash test can trigger `PostToolUse` or `PostToolUseFailure`. At `SessionStart` Richi suppresses a duplicate hint already in project rules. |
| Cursor · `cursor` | Explicit `--chat cursor:<id>` on every call | `beforeSubmitPrompt` and `preCompact` stay silent. A subsequent tool event can carry the reminder. |
| Antigravity · `antigravity` | `ANTIGRAVITY_CONVERSATION_ID` or explicit `--chat antigravity:<id>` | A `run_command` result with an exit code or error can prompt a review at the next `PreInvocation`. Only the root conversation qualifies. |
| Codex · `codex` | `CODEX_THREAD_ID` | A completed test can trigger a hint even with plain text output. Verify the outcome before saving. An inherited ID from another thread can suppress the event. |

Direct checks such as `pytest` or `go test` can qualify. Routine edits,
unrecognized commands and background jobs without a result can pass silently.
When Cursor or Antigravity supplies project roots, the hook needs exactly one
absolute root and a working directory within it.

A supported subagent completion can prompt the parent. In Codex, Richi pairs
the `spawn_agent` receipt and `SubagentStop` by a hash of the child ID while
the parent turn is open. Codex clients 0.144.2 and 0.144.4 did not list
`Interrupt` in our checks. After an interruption, check the journal manually.

### Setup and delivery

New connections default to `remind`. Setup preserves existing modes, including
`off` for older connections without hooks, unless the user chooses
`--checkpoint-hooks` (see `richi help setup`). After a launcher upgrade,
refresh each affected handler in Settings or repeat setup for that agent
when requested. Relay permission instructions from `next_step`. Ask the user
to check the commands in the client (in Codex, `/hooks` or Settings → Hooks)
and start a new chat. A saved mode alone does not establish client approval.

`remind` never requests another model call. In `once`, an outstanding result
at a normal stop can trigger one extra review, at most once per ten minutes
per workspace, agent and chat. Set `RICHI_CHECKPOINT_HOOKS=off` in the host
environment to silence both the built-in handler and the rules hint.

If the built-in handler times out before Richi verifies the chat context, it
drops the event. Otherwise the next successful callback can recover up to
8 signals from the last 10 minutes. The workspace binding, agent, project,
path, mode, task assignment and journal revision must still match. A delayed
`Stop` never triggers a paid follow-up. Check `checkpoint list` for the result.

### Other clients

[Register the agent](AGENT_SKILLS.md#describe-another-agent) with
`richi skill-sources` when requested. Registration alone installs no hooks.
The adapter must send events and deliver the response. Replace the fictional
`local-client` and `local-client:sample` below with the registered agent ID
and this chat's stable, bound ID. Run from the checked project.

Send one normalized JSON object on stdin (up to 2,048 characters), then
close stdin. This example sends a failed test result.

```sh
printf '%s\n' '{"event":"failure","id":"a42a8c0b513b0959154bbe8294dc5c2608c1ac6ae22a622b680dcb4b810594ea"}' | \
  richi --chat local-client:sample --project-path . checkpoint hook --agent local-client --mode remind
```

- Send `start` or `resume` when the chat opens, `prompt` for each user turn,
  `result` or `failure` for evidence, `compact` for context loss and `stop`
  or `cancel` at the end. Send `ack` after a successful `checkpoint put`.
  Richi checks the assigned journal for a new revision.
- For a single signal without JSON, use `--event`. Sending `--event resume`
  changes temporary delivery state and can reset a pending review. Use
  `checkpoint resume TASK` to read interrupted work.
- Optional `id` and `turn` are lowercase SHA-256 digests of technical IDs.
  Give each event its own ID, reuse it on retries and keep the turn ID
  stable within a turn. Mark automatic continuations with `continuing: true`.
  Use `silent: true` to defer delivery to a later event such as `tick`.
- For `action: remind`, pass `message` to the model as context. If the user
  allows a final review, pass `--mode once` throughout the turn and honor
  `action: continue` only at a live normal stop. Pass `message` to the model
  as the instruction for that single review. Ignore `none`, errors and timeouts.
  To disable the integration, stop sending events.

Never send raw host payloads. Richi stores digests and delivery state in a
private `richi-checkpoint-hooks` directory under the user cache. It retains
up to 32 event IDs per chat and 512 chats, pruning entries older than 24 hours
on the next event. It does not retain prompts, commands, output or skip reasons.

## Resume a task

Follow [workspace and project checks](../SKILL.md) first. These examples assume
a fictional project `demo` and an existing task `task:EXAMPLE-17` in that project.
Use the exact task ID from `entry get`, without adding `entry:`. A task can be
on or off the board. Select one registered project with `--project ID` or global
`--project-path PATH`. For repository work, keep the path on every call.

```sh
richi --project-path . brief EXAMPLE-17 --project demo --for-planning --include-hypotheses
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

For a shared task, select the project first. The default **Task** tab shows
the active step or, if none is active, the latest checkpoint. The summary
also shows how many checkpoints and branches the task has.

Open **Task timeline** in the same task to use the full width of the card.
On wide screens, use the arrows to scroll along the line. On narrow screens,
the checkpoints form a short vertical list. Each page shows up to 20 checkpoints
from one line. Use **Earlier** and **Later** to change pages.

Select a checkpoint to see a short list of decisions that depend on it directly
or through other checkpoints. Select it again to close it. Only one checkpoint
opens at a time.

Select **Branches** under a checkpoint to see the main line and the branches
that start there. On the diagram, use **+ Branches** or **− Branches** at each
parent checkpoint to expand or collapse its branches independently. This also
works inside a branch. Select **Full tree** on the timeline to see all revisions
of this task in the selected project, across all pages. From the diagram,
**Expand all** reveals the remaining branches. **Collapse all** returns to the
timeline.

On a large tree, scroll within the diagram, click the minimap or enter a
checkpoint number in **Go to checkpoint #**. A jump by number expands the path
to a hidden checkpoint. Select the checkpoint to see its details and dependent
decisions below the diagram. **Open on path** takes you to that revision on
its own line.

Switch to **Latest by topic** or **Full history**. Follow **Topic history** to
see revisions of one decision. Use **Continue research** (also available from a task
card on the map) to inspect interrupted topics, surviving temporary files and a
plain-text continuation prompt with CLI verification commands. Use **Compare
with previous** or **Select to compare** to compare the original text of two
revisions. **Decision impact** shows downstream dependents. Expand **Sources
and links** to see the evidence and dependencies.

**Final report** opens a formatted summary of the task decisions. The
consolidated table displays measurement values literally, including formulas
such as `10*20*30`. Tables in your own text can use Markdown emphasis. Expand
**Markdown source** to inspect the original text. **Copy Markdown** copies
that source.

Check `current`, `needs_recheck`, `recheck_reasons` and the cited evidence before
using a result. Compare it with the current code, issue and target environment.
A recorded next step or decision alone grants no permission to act.
Closing a task preserves the history. Once a task has checkpoints in a project,
keep its kind and that project on the task. Marking the task as superseded
flags its checkpoints for review.

## Record a decision or attempt

When writes are authorized, record a decision or result as soon as it
changes what another agent should try, avoid or verify. A rejected option,
a corrected measurement and a failed experiment all qualify. Skip routine
edits, progress updates and repeated checks that add no evidence. Before a
pause or handoff, save where work stopped, what remains unknown and the next
check. Keep the same `topic` for revisions. Separate proposals from explicit
owner decisions. A planned test has no measured outcome yet.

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
Each checkpoint is limited to 6000 compact JSON characters. A task can have
up to 1000 topics per project. You can still add revisions to those topics
at the limit. Keep detailed logs and reports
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
project, and `cleanup_experiment` to a 32-character hex ID returned by
`richi cleanup start` in this workspace and project so interrupted runs can
check whether temporary files or worktrees survived on disk.
Before a chat calls [`tracker finish`](TRACKER.md) with `--experiment`,
save a current outcome with that same `cleanup_experiment`. If there was
no outcome, give the reason with `--checkpoint-skip`.
A source of the form `entry:<id>` must also belong to this project.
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
`evidence_revisions`, `confirmation_review`, `confirmation`, `needs_recheck` and `recheck_reasons`.

When a cited entry or an upstream topic checkpoint changes without affecting a
current topic's conclusion, re-pin the current checkpoint without resending its
full JSON payload:

Read `confirmation_review` in `checkpoint list`. Check the listed dependency IDs and entry revisions against the evidence you verified. Replace TOKEN with `confirmation_review.token`. Review again if inputs changed during verification. For a lost reply, retry with identical arguments including the token.

```sh
richi --project-path . checkpoint confirm task:EXAMPLE-17 batch-1 --id batch-2 --project demo --review-token TOKEN --reason "Formatting edit on experiment card only"
```

`checkpoint confirm` verifies that `batch-1` is still the topic's current head,
checks that every cited entry and upstream dependency remains valid and not
superseded, advances replaced `depends_on` references to their current topic
heads, and appends `batch-2` (`base: "batch-1"`). Retry with the same ID,
author and reason to get `replayed`. Verify the evidence yourself first.
If the conclusion changed, use `checkpoint put` instead.

Current topic checkpoints (`topic`, `summary`, `why`, `conditions` and inline
`measurements`) are also searchable through `recall`, `brief` and
`tracker list --query`, so tried or rejected hypotheses discover the owning task
without its ID. Completing a task via `tracker finish` includes
`checkpoint_readiness` when unfinished or `needs_recheck` topics remain.

## Report a scenario result

For a project run linked to a task, check `step.checkpoint_capture` and the
[report requirements](SCENARIOS.md). Set `checkpoint.task` to `user_task_id`.
Use `artifact_task_id` only for the run's artifacts. Choose exactly one field
alongside `task` in the top-level `checkpoint` object.

| Field | When to use it |
|---|---|
| `point` | Send one complete `checkpoint put` object. Richi saves it and the accepted report in one transaction. |
| `id` | The current checkpoint already describes this outcome. Check its sources and `needs_recheck` first. For `cleanup_experiment` or working-tree Git sources, save with `checkpoint put` first and cite the resulting ID. |
| `skip` | Nothing new belongs in the journal. Explain why in one nonempty line of up to 300 characters. Richi keeps the reason on the step. |

On a successful `measurement_evidence` step, omit `point.sources` to reuse
the attached artifacts and their checked measurements. To cite a subset,
supply only the relevant references. For each matching attachment Richi
fills in the missing type, file hash and measurements. For a large report,
select the decisive rows in `sources[].measurements` to keep the checkpoint
within its size limit. Use an object of string values for `conditions`.

An `in_progress` checkpoint cannot satisfy a required outcome. Suppose a trial
failed before it could measure latency. This report preserves the missing
input and the next check without claiming a latency result.

```json
{
  "status": "failed",
  "summary": "The load generator could not read the sample.",
  "reason": "The input file was empty.",
  "checkpoint": {
    "task": "task:EXAMPLE-17",
    "point": {
      "id": "load-1", "topic": "load-sample", "base": null,
      "stage": "trial", "status": "inconclusive", "by": "agent",
      "summary": "No latency measurements are available.",
      "why": "The generator read zero rows.",
      "sources": [{"reference": "https://example.invalid/trials/18", "locator": "Line 6"}],
      "next_step": "Check the sample row count before retrying."
    }
  }
}
```

If `load-1` is already current and verified, use
`"checkpoint":{"task":"task:EXAMPLE-17","id":"load-1"}`.
Check `checkpoint` in the accepted response or the step in `scenario status`
to see the recorded ID or skip reason. A rejected report leaves the step
claimed and creates no inline checkpoint. Correct the report before resubmitting.

## Record a trial on a side branch

Suppose a four-worker trial followed the two-worker decision `batch-1`. One
worker failed to start. Keep the decision in place and record the failed trial
under a new topic. Save this example as `trial.json`.

```json
{
  "id": "trial-4w-1",
  "base": null,
  "branch_from": "batch-1",
  "topic": "four-worker-trial",
  "stage": "load test",
  "status": "invalid",
  "summary": "The run cannot establish latency with four workers.",
  "why": "Only three workers started.",
  "by": "test engineer",
  "conditions": {"rows": "50", "workers": "3"},
  "sources": [{"reference": "https://example.invalid/trials/18", "locator": "Startup log, line 7"}],
  "next_step": "Check the startup error before retrying."
}
```

```sh
richi --project-path . checkpoint put task:EXAMPLE-17 --project demo --json trial.json
```

In **Task timeline**, select **Branches** at `batch-1`. On the diagram,
follow the line to `four-worker-trial` and select `trial-4w-1` to inspect
the failed trial. The branch stays attached to
`batch-1` even if `batch-2` has since replaced it.
Use the exact ID of any earlier checkpoint in this task and project for
`branch_from`. Several branches can start at the same point. To nest
a branch, start a new topic from a checkpoint on an existing branch.

Topics created without `branch_from`, including older topics, stay on the main
line. To continue the trial, use its current checkpoint ID as `base` and omit
`branch_from`. Revisions inherit the original branch point and cannot move it.
Branch placement alone never triggers a recheck. Use `depends_on` separately
when a conclusion relies on another topic's current checkpoint.

## Check before repeating work

Pass one `--condition KEY=VALUE` per key in the proposed configuration.

```sh
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=2
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=4
```

The first call matches both conditions and returns `reuse`. The second returns
`compare_changes` and reports
`"workers": {"previous": "2", "proposed": "4"}` in `changes`. Keys and string
values must match exactly. A missing value on either side appears as `null`;
when recorded keys are omitted from the check, `omitted_conditions` lists them,
and `suspected_key_drift` flags likely key renames (such as `workers` versus
`worker_count`). When a topic has no checkpoint yet, `existing_topics` lists the
task's recorded topics ranked by similarity so topic typos are caught before
creating duplicate streams. Read the returned `checkpoint` and treat `action` as
advice. The check neither writes memory nor starts a run.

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

## Recover interrupted experiments

Use `checkpoint resume` to inspect unfinished (`in_progress`, `invalid`,
`inconclusive`, `proposed`) or invalidated (`needs_recheck`) topics alongside
any settled constraints from other topics of the task. Pass `--topic` to focus
on one topic or reconsider an existing decision under new conditions.

```sh
richi --project-path . checkpoint resume task:EXAMPLE-17 --project demo
richi --project-path . checkpoint resume task:EXAMPLE-17 --project demo --topic batch-size
```

Each returned item classifies `recovery_action` (`resume_scratch` when the linked
`cleanup_experiment` directory is intact, `recreate_environment` when temporary
files were cleaned or lost, `resume_step`, `recheck_evidence`, `fix_and_rerun`,
`collect_missing_evidence`, `await_decision` or `revisit_conditions`), checks
whether cited project artifacts and entries remain available at their recorded
revisions, and lists plain-text CLI verification commands in `continuation`.
Recorded commands and prompts are historical context only and are never executed
automatically.

## Compare two versions of a conclusion

Compare two checkpoints of the same task and project with `checkpoint diff`,
such as a revision against its `base` or two competing topics:

```sh
richi --project-path . checkpoint diff task:EXAMPLE-17 batch-1 batch-2 --project demo
```

The response reports `lineage` (`direct_revision`, `ancestor`,
`reverse_ancestor`, `identical`, `divergent` or `separate_topics`), changed
scalar fields (`field_changes`), added, removed or modified `condition_changes`,
numerical `measurement_changes` with exact decimal `delta` values when both
sides are numeric, `source_changes`, `dependency_changes` and `validity_changes`.

## Trace the impact of an erroneous decision

Before or after marking a checkpoint `invalid`, `rejected` or superseded, inspect
what relies on it across the task and project:

```sh
richi --project-path . checkpoint impact task:EXAMPLE-17 batch-1 --project demo
```

`affected_checkpoints` lists direct and transitive dependents across all topics
with their exact `chain`, flagging active conclusions (`active_risk: true`) and
distinguishing historical revisions whose topic already moved to an unaffected
head (`topic_migrated: true`). `remediation_order` sorts affected current topics
upstream-first so each topic can be revised against updated parent heads. The
response also checks whether the task's `decision_card` or other project records
cite the same experiment or artifacts.

## Assemble a final task report

`checkpoint report` returns JSON with topic conclusions, items requiring recheck,
rejected alternatives, failed attempts, consolidated measurements and deduplicated
sources. The `markdown` field contains the report source.

```sh
richi --project-path . checkpoint report task:EXAMPLE-17 --project demo
richi --project-path . checkpoint report task:EXAMPLE-17 --project demo --language en --output ./example-17-report.md
```

`ready_to_close` is `true` only when at least one topic exists and no current
topic is unfinished or flagged with `needs_recheck`. The `--output` option
writes the `markdown` field to a new file accessible only to its owner.
Existing files are never overwritten. Publish the report to the workspace
store with [`artifact put`](ARTIFACTS.md) under `--type report` and
`--task task:EXAMPLE-17`.

## What changes the next action

Inspect `condition_match` in `brief` and `recall`. An `exact` match places every requested pair on one current checkpoint. Verify an `approximate` match. The `checkpoint check` action compares the current revision. Inspect changed inputs first. Its `past_attempts` include up to three prior failed attempts with identical conditions among the last 100 topic revisions. Read history if `past_attempts_truncated` is true.

When using `checkpoint resume`, check the basis of active topics first. The prompt lists up to eight settled topics. The complete JSON includes the rest. Resume verifies local artifact and snapshot bytes. Check `external` references separately. Missing or unchecked local files require review. For a shared task, `checkpoint_scope_warning` at finish reminds you that readiness covers only the selected project.

A confirmation preserves the decision author and retry reason. Fields `confirmation.by` and `confirmation.reason` identify the review. It adds a revision without counting another trial. If a legacy cycle blocks repair, inspect `remediation_blocked_by_cycle` and correct the dependency with a new `put` revision.

The publication command from the task checks the reviewed Markdown with `--expected-sha256`. Reopen the report if it changed. A failed write stops publication.

In `checkpoint resume`, `past_attempts` contains up to three prior failed attempts from the most recent 100 revisions. Use `--topic` to restrict the history scan to one topic. Check `evidence_changes` in `checkpoint diff` to compare pinned entry revisions. Confirmation details count toward the 6000-character checkpoint limit.
