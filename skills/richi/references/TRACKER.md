# Project tracker and board

English | [Русский](TRACKER.ru.md)

A to-do records a thought. A backlog task describes an expected outcome. Planning puts the task on the board, where one person or agent can claim it and record a result.

## From thought to result on the project page

1. In a regular terminal, select the intended workspace and run `richi map` to open an editable map. Select the project node and choose **Открыть страницу проекта** on its map card. On the project page, choose **EN** for English if needed.
2. In **Overview**, choose **Capture a thought**. Enter a title and press **Capture**. The thought appears in **To-do**.
3. For that thought, choose **Promote to task**, keep **Create a task**, enter the **Expected outcome** and press **Save**. The **Promoted** list opens. Choose **Backlog** to find the new task.
4. Choose **Plan**. The **Board** opens with the task in **Planned**. **Claim task** moves it to **In progress** and shows the owner.
5. To record an idea while working, open the task and choose **Capture a task thought**. The form fills in the source. Enter the thought and press **Capture**. It appears in To-do and as a sticker on the source task. If you later promote it, you can follow the links to both tasks.
6. Return to the in-progress task. To complete it, choose **Finish**, enter the work result and confirm with **Finish**. The task moves to **Done**.

Task cards render Markdown in full descriptions and results. If you see a plain-text excerpt, choose **Read more** to see the formatted text. The card displays task rules verbatim.

The board previews the first two tasks awaiting planning. **Full backlog** opens the rest. **Workspace agents** lists integrations and custom agents. Each claim uses the identity of the caller. The editable map and regular terminal use the ID `human:local`, shown as **You (local)** on the board. A bound agent chat uses `chat:<chat ID>`.

Use **Knowledge** to search the project's materials, concepts and tools. Filter by type or hypothesis and open a result to read its sources. If the tab reports a draft storage problem, copy your text before navigating away. If a command could not be sent, restore access to tab storage and submit it again.

## Agent walkthrough

The board requires schema 5. Start in the registered project checkout, bind the chat to the workspace chosen by the user and verify the project. Replace `demo` with its project ID. The example creates a new thought and task. Substitute the returned IDs wherever `TODO_ID`, `TASK_ID` and `CLAIM_ID` appear. Keep any chat argument your integration requires on every call. [Workspace and project checks](WORKSPACES.md)

A thought can be project-wide or cite an existing graph node or HTTP(S) URL. Save a fresh `--request-id` for each intended change before sending it. If the reply is lost, resend the same arguments and key. That returns the original receipt. Read the current board row before resuming work.

**Capture and promote.** Use `todo_id` from the capture receipt. Check for an existing task first. For this new task, supply the outcome and keep the returned `task_id`.

```sh
richi --project-path . tracker capture "Keep benchmark reports" --project demo --request-id capture-demo-1
richi --project-path . tracker list --project demo --view tasks --query benchmark
richi --project-path . tracker promote TODO_ID --project demo --outcome "Open a saved report from a second chat" --request-id promote-demo-1
richi --project-path . tracker list --project demo --view backlog
```

**Plan and claim.** Read `revision` from the planned row (1 for this new task). Claim it before beginning work. Only one claim can succeed at that revision. If another agent gets there first, the conflict shows the current owner. Leave the work with that owner. A successful claim returns a private `claim_id` and a new revision (2 here).

```sh
richi --project-path . tracker plan TASK_ID --project demo --request-id plan-demo-1
richi --project-path . tracker list --view planned --project demo
richi --project-path . tracker claim TASK_ID --project demo --revision 1 --request-id claim-demo-1
richi --project-path . tracker list --view in_progress --project demo
```

[Load the task's local rules](RULES.md#instructions-for-one-task) in the
registered project tracking it. Recheck on resume or switch. Apply only
`task_rules.rules` from this check to the selected assignment alongside
standing rules. Stop dependent actions if the check fails or the field is
missing. Ask about conflicts.

```sh
richi --project-path . rules show --task TASK_ID --revision 2 --claim-id CLAIM_ID
```

Recheck after adding a rule, before consequential actions and before finishing.
If the selected project has task rules, include `--task-rules-token TOKEN`
in either `tracker finish` example below. Use `task_rules.finish_token` from
the latest check for this claim and set. Omit the option for an empty set
or a local operator. On `task_rules_changed`, the claim stays active. Reread
the rules, apply them, recheck the result and retry with the new token.
If replaying a successful request, keep all arguments unchanged.

**Keep the next agent informed.** Chat receipts for `claim`, `release` and `finish` include `checkpoint_hint` and `checkpoint_guidance`. Read the current journal before retrying an experiment. When authorized, [save a checkpoint](CHECKPOINTS.md) for a decision, a changed assumption or an unsuccessful or paused trial. Before a handoff, record what remains to be checked. Skip routine edits. A board transition does not create a checkpoint.

**Finish an experiment.** Add `--experiment EXPERIMENT` to the finish command below, using the ID from `richi cleanup start`. Richi builds a read-only inventory before marking the task done and includes it in `cleanup_report`. Show it to the user for separate approval of individual paths. [Experiment cleanup](CLEANUP.md)

For a chat assignment, save the outcome first with `checkpoint put`. Set `cleanup_experiment` to that same ID. Richi looks for a current checkpoint in this task and project with no `needs_recheck` flag. Outcomes include `done`, `accepted`, `rejected`, `invalid` and `inconclusive`. A proposal or an ongoing trial cannot serve as the outcome. If Richi returns `checkpoint_required`, the claim stays open. Check the journal, record the missing result and retry. The successful receipt includes `checkpoint_id`.

If there was no outcome to record, use `--checkpoint-skip` with a reason on one line (1–300 characters). The reason appears in the receipt as `checkpoint_skip`. Keep it unchanged when retrying a successful request. This option requires `--experiment`. Finishing without an experiment or as a local operator needs no checkpoint.

```sh
richi --project-path . tracker finish TASK_ID --project demo --revision 2 --claim-id CLAIM_ID --result "Prepared the fixture" --request-id fixture-1 --experiment EXPERIMENT --checkpoint-skip "Only generated disposable test files"
```

**Capture a related thought and finish.** For `--source`, prefix the entire returned task ID with `entry:`. For example, `task:abc` becomes `entry:task:abc`. For board commands, `--task-id`, `entry get` and `tracker history`, use the original ID. Finish with the revision and private ID from your claim and describe the actual result.

```sh
richi --project-path . tracker capture "Compare memory across runs" --project demo --source entry:TASK_ID --request-id capture-demo-2
richi --project-path . tracker finish TASK_ID --project demo --revision 2 --claim-id CLAIM_ID --result "Opened the saved report from a second chat" --request-id finish-demo-1
richi --project-path . tracker list --project demo --view done
```

**Review rules after completion.** Finishing disables all sets. On `finish`,
`release` and `requeue`, `task_rules_disabled: true` covers only the selected
project. Only `finish` can report `other_task_rules_disabled: true` when other
projects tracking the task retain rules. The flag omits their names and text.
Tell the user about each flag.

Once the task reaches **Done**, the finishing chat or local operator can
[review rules for deletion](RULES.md#instructions-for-one-task). Choose a
project on the editable task card with the project filter cleared or pass its
ID or path to `rules task-review`. Show the project, task ID, board revision,
set version and all rules without applying them. Keep the text unless the user
separately approves deleting that exact set and version.

## Reconstruct the work

Which fields changed on the task card? `entry get --history` returns the entry revisions with before/after values.

```sh
richi --project-path . entry get TASK_ID --history
```

Who took the task and what result did they record? Tracker history shows changes newest first, including the claim owner, the finish result and the history of to-dos promoted into the task. Replays and operations that changed nothing add no event. For one thought's history, pass its own `todo_id`.

```sh
richi --project-path . tracker history TASK_ID --project demo
richi --project-path . tracker history TODO_ID --project demo --limit 25
```

Which thoughts arose while doing this task? Filter by its source reference. This finds the thought recorded during work, including after it has been promoted into a different task. To find the thoughts promoted *into* this task, filter by the destination `--task-id`.

```sh
richi --project-path . tracker list --view all --source entry:TASK_ID --project demo
richi --project-path . tracker list --view promoted --task-id TASK_ID --project demo
```

## Other paths

**Set aside an open thought.** Defer and later restore it. Use the `todo_id` of the second, still-open thought from the walkthrough for `OPEN_TODO_ID`.

```sh
richi --project-path . tracker defer OPEN_TODO_ID --project demo --request-id defer-demo-1
richi --project-path . tracker list --view deferred --project demo
richi --project-path . tracker restore OPEN_TODO_ID --project demo --request-id restore-demo-1
```

**Add defined work directly.** A title and expected outcome put a new task in the backlog. A tracked task awaiting planning is eligible for `plan` if its `work_state` is empty or `planned`. A task already on the board in Planned stays there. Linking an existing `implemented` task does not make it eligible for planning.

```sh
richi --project-path . tracker add "Measure index memory" --project demo --outcome "Attach a peak-memory report" --request-id add-demo-1
```

**Link to an existing task.** Use the restored thought and a task ID from the same project. For `DESTINATION_ID`, use the `task_id` returned by `add`. The thought keeps the task where it arose as its source. Attaching a thought keeps the task's work state. A newly created task points to its thought through `originated_from`. An attached thought points to the existing task through `linked_to_task`.

```sh
richi --project-path . tracker promote OPEN_TODO_ID --project demo --task-id DESTINATION_ID --request-id link-demo-1
```

**Release an active claim.** If the owner needs to stop before finishing, use `release` in the claiming chat. Substitute the ID, private claim ID and current revision of an **in-progress** assignment. This returns it to Planned. Both `release` and `requeue` end the assignment and keep the rules for the next claim. Stop applying them immediately.

```sh
richi --project-path . tracker release TASK_ID --project demo --revision 2 --claim-id CLAIM_ID --request-id release-demo-1
```

**Recover a task if the owner is unavailable.** A local operator opens the editable board or uses a regular terminal in the intended workspace. Check the owner and current revision before requeuing. Substitute that revision for the example value `2`. Recovery is recorded and expires the old claim.

```sh
richi --project-path . tracker list --view in_progress --project demo
richi --project-path . tracker requeue TASK_ID --project demo --revision 2 --request-id recover-demo-1
```

## Project and workspace search

The default list is `todos`. `backlog` includes tasks awaiting selection and those already planned. `tasks` includes existing project tasks at any stage. `all` also includes thoughts. `--query` accepts text, a native ID or its graph reference. The board assignment and revision are shared across projects for the same task. Change its stage in a project where the tracker manages it. The board tracks the assignment separately from the technical work state, such as implementation or release.

A checked project path scopes reads to its project. Omit both `--project-path` and `--project` for a workspace-wide search. Follow `next_offset` while `has_more` is true. Each page reflects the state at read time. Other agents' updates can move rows between pages.

```sh
richi tracker list --view backlog
richi tracker list --view all --query benchmark --limit 25 --offset 0
```
