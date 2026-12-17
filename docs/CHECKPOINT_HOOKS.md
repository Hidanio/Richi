# Hand off a task to another agent without repeating a failed experiment

English | [Русский](CHECKPOINT_HOOKS.ru.md)

Claude Code tested batches of 50 rows. With two workers the service was too slow. Tomorrow Codex will take over. What should it check first?

**Count the workers.** If there are still two and the evidence holds, there is no reason to repeat the same trial. If there are four, the old measurement alone cannot tell you how the new configuration will perform.

Save a **checkpoint** in the task journal so the next agent can tell the difference. It records the decision, the reason and the conditions under which it applies. A **hook** responds to a chat event and prompts the agent to consider the result. A checkpoint appears only when a person or agent saves it.

[Choose a mode](#modes) · [Record a result](#record) · [Hand off a task](#handoff) · [Check conditions](#check) · [Troubleshoot](#diagnose)

<a id="modes"></a>
## Which mode should I use?

Start with `remind` for prompts without extra model calls. The agent receives the prompt. You might never see a notification.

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

Suppose the agent runs `go test` or `pytest` and the client reports an outcome. A hook can ask the agent whether the result changes a decision. A routine edit or a background command without a known outcome can pass silently.

![After a prompt, the agent can record a new finding, cite an existing checkpoint or dismiss a repeat.](assets/checkpoint-review.svg)

If a finding changes the next step, ask the agent to record it on the task. If a current checkpoint already covers the result, the agent can cite it with `--covered`. If nothing changed, the agent can explain why with `--skip`. Both dismiss the reminder without adding a checkpoint.

**What to ask in chat**

> Save the service owner’s batch size decision on the task. Include what we measured, where to find the report and when we should reconsider the rejection. Do not run the test again.

**Sample journal entry** · Fictional task `task:EXAMPLE-17`, project `demo`, topic `batch-size`.

| Field | Checkpoint `batch-1` |
| --- | --- |
| Decision | The service owner rejected batches of 50 rows with two workers. |
| Reason | Across 1,000 requests, the 95th percentile of response time was 230 ms against a 200 ms target. |
| Evidence | Row 2 in the trial report and comment 4 in the owner’s review. |
| Next step | Check the worker count in the target environment. Reconsider the decision if the count changes. |

Include exact links to the evidence in your own record. The [complete example](../skills/richi/references/CHECKPOINTS.md#record-a-decision-or-attempt) uses fictional URLs. If you pause before reaching a decision, record where you stopped and what remains unknown.

<a id="handoff"></a>
## How do I continue in a different chat?

Both chats need access to the same Richi database, workspace and registered project. Matching project names on different computers are insufficient. Each chat has its own workspace binding. The task journal remains available with hooks turned off.

![Claude Code saves a decision in the task journal. Codex reads it in another chat and checks whether the conditions still hold.](assets/checkpoint-handoff.svg)

**For a second opinion**, open the task card on the board. Select the project if the task is shared. In **Task timeline**, expand the checkpoint and check its sources. Choose **Continue research → Copy chat prompt**, review the text and share it with the other agent. Reading the journal does not require a change of owner.

**To transfer responsibility**, also hand over the board assignment.

1. In the first chat, ask Claude Code to save important findings, check the journal and release the task with `tracker release`. The task returns to Planned. Releasing it does not create a checkpoint.
2. In the new chat, confirm the same workspace and project. Ask Codex to run `tracker claim` with the current revision and load the task rules for its new assignment. The old `claim_id` stays in the first chat.
3. Before continuing, ask the agent to check the journal and evidence. [Assignment steps and recovery if the original chat is unavailable](../skills/richi/references/TRACKER.md)

**A first message for Codex**

> Continue task `task:EXAMPLE-17` in project `demo`. Read the journal first. Why did we reject batches of 50 rows? Check the worker count in the target environment. Tell me what still applies and what needs another look. Do not start a new trial yet.

The agent can read the saved decision and its references. Hooks do not forward the first chat’s messages, commands or terminal output. A hint in project rules points to the journal. The agent still needs to read it.

<a id="check"></a>
## How do I know the decision changed what the next agent does?

Ask the second agent to name the checkpoint, the condition and the next action. To verify the result from the CLI, run these commands inside the project directory. Substitute your own task ID, project ID, topic and conditions.

```sh
richi --project-path . checkpoint list task:EXAMPLE-17 --project demo --topic batch-size
richi --project-path . checkpoint resume task:EXAMPLE-17 --project demo
```

In this example, the journal contains `batch-1`. The `resume` response lists it under `settled` because the owner made a decision. The list of unfinished steps, `items`, can be empty. Check external references yourself. If the checkpoint has `needs_recheck` set, investigate the reason first.

```sh
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=2
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=4
```

| Conditions | Returned `action` | What Codex should do |
| --- | --- | --- |
| 50 rows, 2 workers | `reuse` | Keep the **rejection** in place. If the evidence is current, skip the repeat. |
| 50 rows, 4 workers | `compare_changes` | Explain how the change could affect the outcome. Propose a trial with four workers. |

Both commands only compare conditions. Obtain permission for a new trial if you do not already have it. You can [branch the new trial from the original decision](../skills/richi/references/CHECKPOINTS.md#record-a-trial-on-a-side-branch).

<a id="diagnose"></a>
## Why didn’t the agent get a reminder?

- **No mode in Settings.** Check for `--checkpoint-hooks` in `richi setup --help` and inspect `checkpoint_hooks` in `richi setup --agent codex --status`. Substitute your agent ID for `codex`. The installed launcher must support hooks even in dev mode.
- **No active task.** Without an assignment the agent can leave a short handoff in its reply. The hook cannot create a task. If the chat has multiple assignments or the owner cannot be verified, Richi stays quiet.
- **A Richi scenario is active.** The scenario has its own checkpoint requirements. Ordinary chat prompts pause while the scenario runs or waits for input.
- **Hooks are on but nothing happened.** Check the chat binding, project, Codex hook approvals and whether the client environment sets `RICHI_CHECKPOINT_HOOKS=off`. That override silences both hooks and the rules hint. Clients deliver different events. For an important finding, ask explicitly for a checkpoint and verify it in the journal.

[Client events, limitations and other integrations](../skills/richi/references/CHECKPOINTS.md#ordinary-chat-events)
