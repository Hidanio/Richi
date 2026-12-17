# Hand off a task to another agent without repeating a failed experiment

English | [Русский](CHECKPOINT_HOOKS.ru.md)

Claude Code tested batches of 50 rows. With two workers the service was too slow. Tomorrow Codex will take over. What should it check first?

**Count the workers.** If there are still two and the evidence holds, there is no reason to repeat the same trial. If there are four, the old measurement alone cannot tell you how the new configuration will perform.

Save a **checkpoint** in the task journal so the next agent can tell the difference. It records the decision, the reason and the conditions under which it applies. A **hook** responds to a chat event and prompts the agent to consider the result. A checkpoint appears only when a person or agent saves it.

[Choose a mode](#modes) · [Record a result](#record) · [Hand off a task](#handoff) · [Check conditions](#check) · [Troubleshoot](#diagnose)

<a id="modes"></a>
## Which mode should I use?

Start with `remind` to prompt the agent without extra model calls. The agent receives the prompt. You might never see a notification.

| Mode in the map | Choose it when | What happens |
| --- | --- | --- |
| **Хуки выключены** · `off` | You decide when to ask for a checkpoint | Checkpoint hooks are off. A hint may still appear in project rules. |
| **Только подсказка агенту** · `remind` | You want a hint during ordinary work and have a fixed budget | Richi can prompt the agent during the turn. It never requests an extra model call. |
| **Подсказка и проверка в конце** · `once` | Losing a finding during a long investigation would cost more than an extra model call | The same hints apply. If a result is still outstanding when the agent finishes its reply, Richi can request one additional review. That call may incur a charge. |

In `once` mode, the review can run at a normal stop. It does not rerun the experiment. Richi waits at least ten minutes between requests for each combination of workspace, agent and chat.

**To change the mode**, run `richi map` and open **Settings → Checkpoint hooks** (**Настройки → Хуки чекпоинтов**). Expand the connected agent’s row, choose a mode, click **Сохранить** (Save) and start a new chat. Each agent has its own setting across all your workspaces. In Codex, review the commands and approve them in `/hooks`.

New connections for Codex, Claude Code, Cursor and Antigravity default to `remind`. Repeating setup keeps the selection. Existing connections without hooks stay off until you enable them. [Connect an agent or configure hooks from the terminal](SETUP.md#checkpoint-hooks)

<a id="record"></a>
## Which results deserve a checkpoint?

Codex can report that a test finished without supplying its exit code. Richi asks the agent to review the result. It does not infer a pass or failure from printed text. If you run Codex inside another chat and it inherits a different thread ID, Richi skips the event to keep the two chats separate. Open an independent chat in the same project to check delivery.

When Codex starts a subagent, Richi matches the `spawn_agent` receipt to `SubagentStop` by a hash of the child ID. Only the parent can receive the reminder. If either event is missing or the parent turn has ended, Richi skips the review. The Codex clients we checked (0.144.2 and 0.144.4) did not list a separate `Interrupt` hook. After an interruption, check the task journal before repeating an experiment.

Suppose the agent runs `go test` or `pytest` and the client reports an outcome. A hook can ask the agent whether the result changes a decision. A routine edit or a background command without a known outcome can pass silently.

![After a prompt, the agent can record a new finding, cite an existing checkpoint or dismiss a repeat.](assets/checkpoint-review.svg)

If a finding changes the next step, ask the agent to record it on the task. In a bound chat the agent can also dismiss the reminder without adding a checkpoint.

- **Already recorded.** The agent can use `--covered` to cite a current checkpoint that needs no recheck. This requires a single confirmed assignment in the project for that chat.
- **Nothing changed.** The agent can use `--skip` to give a short reason. Neither option satisfies mandatory task or scenario checks.

**What to ask in chat**

> Save the service owner’s batch size decision on the task. Include what we measured, where to find the report and when we should reconsider the rejection. Do not run the test again.

**Sample journal entry** · Fictional task `task:EXAMPLE-17`, project `demo`, topic `batch-size`.

| Field | Checkpoint `batch-1` |
| --- | --- |
| Decision | The service owner rejected batches of 50 rows with two workers. |
| Reason | Across 1,000 requests, the 95th percentile of response time was 230 ms against a 200 ms target. |
| Evidence | Row 2 in the trial report and comment 4 in the owner’s review. |
| Next step | Check the worker count in the target environment. Reconsider the decision if the count changes. |

Include exact links to the evidence in your own record. The [complete example](../skills/richi/references/CHECKPOINTS.md#record-a-decision-or-attempt) uses fictional URLs.

<a id="handoff"></a>
## How do I continue in a different chat?

Both chats need access to the same Richi database, workspace and registered project. Matching project names on different computers are insufficient. Each chat has its own workspace binding. The task journal remains available with hooks turned off.

![Claude Code saves a decision in the task journal. Codex reads it in another chat and checks whether the conditions still hold.](assets/checkpoint-handoff.svg)

Open the task card on the board. Select the project if the task is shared. In **Task timeline**, expand the checkpoint and check **Sources and links**.

**For a second opinion**, leave the task with the first agent. The second agent can read the journal without claiming the task. Give it a read-only request.

> Give me a second opinion on checkpoint `batch-1` for task `task:EXAMPLE-17` in project `demo`. Read the journal and sources. Does the conclusion apply to four workers? Do not claim the task, write anything or run trials.

**To transfer responsibility**, also hand over the board assignment.

1. In the first chat, ask Claude Code to save important findings, check the journal and release the task with `tracker release`. The task returns to Planned. Releasing it does not create a checkpoint.
2. In the new chat, confirm the same workspace and project. Ask Codex to run `tracker claim` with the current revision and load the task rules with `rules show --task` using the new assignment details. The old `claim_id` stays in the first chat. [Recover a task if the original chat is unavailable](../skills/richi/references/TRACKER.md#other-paths)
3. The `checkpoint_hint` field in the `tracker claim` response gives the command to read the journal. Ask Codex to read the entries and check the evidence. When loading general project rules, Richi may also return a `checkpoint_reminder`.

For a task summary, choose **Continue research → Copy chat prompt**. For one topic, choose **Continue topic** on that checkpoint. Review the text before sending it. The task prompt includes up to eight settled topics.

**A request after the handoff**

> Continue task `task:EXAMPLE-17` in project `demo`. Read the journal first. Why did we reject batches of 50 rows? Check the worker count in the target environment. Tell me what still applies and what needs another look. Do not start a new trial yet.

Hooks do not forward messages, commands or terminal output. Save important findings with a link to the source so the next agent can find them.

<a id="check"></a>
## Does the previous decision still apply?

Ask the second agent to name the checkpoint, the condition and the next action. The following example assumes [checkpoint `batch-1`](#record) exists. Substitute your own task ID, project ID, topic and conditions.

Run the commands inside the registered project in a bound chat or a terminal using the same workspace. The project path alone cannot select a workspace. If your regular terminal uses a different workspace, add `-w NAME` immediately after `richi` in each command. In an agent chat, use its existing binding.

```sh
richi --project-path . checkpoint list task:EXAMPLE-17 --project demo --topic batch-size
richi --project-path . checkpoint resume task:EXAMPLE-17 --project demo
```

The `resume` response lists the rejection `batch-1` under `settled` as a constraint. The list of unfinished steps, `items`, can be empty. Check external references yourself. If `needs_recheck` is `true`, investigate the reason first.

```sh
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=2
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=4
```

| Conditions | Returned `action` | What Codex should do |
| --- | --- | --- |
| 50 rows, 2 workers | `reuse` | Keep the **rejection** in place. If the evidence is current, skip the repeat. |
| 50 rows, 4 workers | `compare_changes` | Explain how the change could affect the outcome. Propose a trial with four workers. |

Both commands only compare conditions. You can [branch the new trial from the original decision](../skills/richi/references/CHECKPOINTS.md#record-a-trial-on-a-side-branch). Run the trial only if authorized.

### If the trial pauses

Suppose you prepared the four-worker environment but have no measurements yet. Before pausing, ask the agent to save a separate topic.

> Record the four-worker trial as `in_progress` under `trial-4`. Link to the test configuration. State that there are no measurements yet and the next step is to verify the configuration before running the test.

To resume the paused trial, select the `trial-4` topic. The `batch-size` topic holds the original rejection.

```sh
richi --project-path . checkpoint resume task:EXAMPLE-17 --project demo --topic trial-4
```

The response lists `trial-4` in `items` and keeps the earlier rejection in `settled`. The next agent can see what is ready and which data is still missing. [Check the test environment and sources](../skills/richi/references/CHECKPOINTS.md#recover-interrupted-experiments)

<a id="diagnose"></a>
## Why didn’t the agent get a reminder?

- **No mode in Settings.** Check for `--checkpoint-hooks` in `richi setup --help` and inspect `checkpoint_hooks` in `richi setup --agent codex --status`. Substitute your agent ID for `codex`. The installed launcher must support hooks even in dev mode.
- **The mode says “Обновите хуки” (update hooks).** Each agent has its own copy of the handler. After updating the launcher, refresh the integration for each affected agent. Click **Обновить** or run `richi setup --agent codex` again to keep the current mode. Check permissions in the client and start a new chat.
- **Richi timed out.** The agent can keep working. If Richi has never verified the chat context, it skips the missed event. Otherwise, on the next event it can use up to 8 signals from the last 10 minutes, without prompts, commands or output. The chat binding, agent, project, path, mode and task assignment must still match. A delayed `Stop` never triggers a paid follow-up. [Check the task journal manually](#check) with `checkpoint list`.
- **No active task.** Without an assignment the agent can leave a short handoff in its reply. The hook cannot create a task. If the chat has multiple assignments in this project or the owner cannot be verified, Richi stays quiet.
- **This chat is part of a Richi scenario.** If the chat started a project or workspace scenario or holds an active step in it, ordinary chat prompts pause while that scenario runs or waits for input. The scenario has its own checkpoint requirements.
- **Hooks are on but nothing happened.** Check the chat binding, project, Codex hook approvals and whether the client environment sets `RICHI_CHECKPOINT_HOOKS=off`. That override silences both hooks and the rules hint. Clients deliver different events. For an important finding, ask explicitly for a checkpoint and verify it in the journal.

[Client events, limitations and other integrations](../skills/richi/references/CHECKPOINTS.md#ordinary-chat-events)
