# Hand off a task to another agent without repeating a failed experiment

English | [Русский](CHECKPOINT_HOOKS.ru.md)

Claude Code tested batches of 50 rows. With two workers the service was too slow. Tomorrow another agent will pick up the task in Cursor. What should it check first?

**Count the workers.** If there are still two and the evidence holds, there is no reason to repeat the same trial. If there are four, the old measurement alone cannot tell you how the new configuration will perform.

Save a **checkpoint** in the task journal so the next agent can tell the difference. It records the decision, the reason and the conditions under which it applies. A **hook** responds to a chat event and prompts the agent to consider the result. A checkpoint appears only when a person or agent saves it.

[Choose a mode](#modes) · [Check your client](#clients) · [Record a result](#record) · [Hand off a task](#handoff) · [Check conditions](#check) · [Troubleshoot](#diagnose)

<a id="modes"></a>
## Which mode should I use?

Start with `remind` to prompt the agent without extra model calls. The agent receives the prompt. You might never see a notification.

| Mode in the map | Choose it when | What happens |
| --- | --- | --- |
| **Хуки выключены** · `off` | You decide when to ask for a checkpoint | Checkpoint hooks are off. A hint may still appear in project rules. |
| **Только подсказка агенту** · `remind` | You want a hint during ordinary work and have a fixed budget | Richi can prompt the agent during the turn. It never requests an extra model call. |
| **Подсказка и проверка в конце** · `once` | Losing a finding during a long investigation would cost more than an extra model call | The same hints apply. If a result is still outstanding when the agent finishes its reply, Richi can request one additional review. That call may incur a charge. |

In `once` mode, the review can run at a normal stop. It does not rerun the experiment. Richi waits at least ten minutes between requests for each combination of workspace, agent and chat.

**To change the mode**, run `richi map` and open **Settings → Checkpoint hooks** (**Настройки → Хуки чекпоинтов**). Expand the connected agent’s row, choose a mode and click **Сохранить** (Save). Each agent has its own setting across all your workspaces.

New connections for the four clients below default to `remind`. Repeating setup keeps the selection. Existing connections without hooks stay off until you enable them. [Connect an agent or configure hooks from the terminal](SETUP.md#checkpoint-hooks)

<a id="clients"></a>
## What should I check in my client?

Check the permission instructions in the map or in the `next_step` field after setup. If your client asks for permission, review Richi’s `checkpoint_bridge.py` commands before allowing them. Open a new chat in the registered project and confirm its workspace.

| Client and agent ID | How Richi identifies the chat | When to expect a reminder |
| --- | --- | --- |
| Claude Code · `claude` | If `RICHI_CHAT_ID` is unavailable, use the exact `--chat claude:<id>` from `SessionStart` on every call. | A test run directly in Bash can trigger a review whether it passes or fails. Check that the client allows the hooks in `settings.json`. |
| Cursor · `cursor` | Use the exact `--chat cursor:<id>` from `sessionStart` on every Richi call, including the first. | A reminder may wait until the next tool event. If the ID is missing, check the Hooks output channel before using Richi. |
| Antigravity · `antigravity` | Richi uses `ANTIGRAVITY_CONVERSATION_ID`. If missing, supply the current `--chat antigravity:<id>`. | After a test, Richi can pass the hint to the agent before the next model call. |
| Codex · `codex` | `CODEX_THREAD_ID` identifies the chat. Use an independent chat to avoid inheriting another thread’s ID. | Approve the reviewed commands in `/hooks` or Settings → Hooks. A completion notice without an exit code can trigger a review. Check the actual outcome. |

**Using another client?** You can read and save checkpoints through the CLI. For automatic reminders, your integration must [send chat events to Richi and deliver the response to the agent](../skills/richi/references/CHECKPOINTS.md#other-clients).

<a id="record"></a>
## Which results deserve a checkpoint?

Suppose the agent runs `go test` or `pytest` and the client reports an outcome. A hook can ask the agent whether the result changes a decision. A routine edit or a background command without a known outcome can pass silently.

![After a prompt, the agent can record a new finding, cite an existing checkpoint or dismiss a repeat.](assets/checkpoint-review.svg)

If a finding changes the next step, ask the agent to record it on the task. In a bound chat the agent can also dismiss the reminder without adding a checkpoint.

- **Already recorded.** The agent can use `--covered` to cite a current checkpoint that needs no recheck. This requires a single confirmed assignment in the project for that chat.
- **Nothing changed.** The agent can use `--skip` to give a short reason. Required task and scenario checks still apply in both cases.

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

You can switch clients or open a second chat in the same client. Both chats need access to the same Richi database, workspace and registered project. Matching project names on different computers are insufficient. Each chat has its own workspace binding. The task journal remains available with hooks turned off.

![The first agent saves a rejection in the task journal. The next agent keeps it for two workers and compares conditions for four.](assets/checkpoint-handoff.svg)

Open the task card on the board. Select the project if the task is shared. In **Task timeline**, expand the checkpoint and check **Sources and links**.

**For a second opinion**, leave the task with the first agent. The second agent can read the journal without claiming the task. Give it a read-only request.

> Give me a second opinion on checkpoint `batch-1` for task `task:EXAMPLE-17` in project `demo`. Read the journal and sources. Does the conclusion apply to four workers? Do not claim the task, write anything or run trials.

**To transfer responsibility**, also hand over the board assignment.

1. In the first chat, ask the agent to save important findings, check the journal and release the task with `tracker release`. The task returns to Planned. Releasing it does not create a checkpoint.
2. In the new chat, confirm the same workspace and project. Ask the next agent to run `tracker claim` with the current revision and load the task rules with `rules show --task` using the new assignment details. The old `claim_id` stays in the first chat. [Recover a task if the original chat is unavailable](../skills/richi/references/TRACKER.md#other-paths)
3. The `checkpoint_hint` field in the `tracker claim` response gives the command to read the journal. Ask the agent to read the entries and check the evidence. When loading general project rules, Richi may also return a `checkpoint_reminder`.

For a task summary, choose **Continue research → Copy chat prompt**. For one topic, choose **Continue topic** on that checkpoint. Review the text before sending it. The task prompt includes up to eight settled topics.

**A request after the handoff**

> Continue task `task:EXAMPLE-17` in project `demo`. Read the journal first. Why did we reject batches of 50 rows? Check the worker count in the target environment. Tell me what still applies and what needs another look. Do not start a new trial yet.

Hooks do not forward messages, commands or terminal output. Save important findings with a link to the source so the next agent can find them.

<a id="check"></a>
## Does the previous decision still apply?

Ask the second agent to name the checkpoint, the condition and the next action. The following example assumes [checkpoint `batch-1`](#record) exists. Substitute your own task ID, project ID, topic and conditions.

Run the commands inside the registered project in a bound chat or a terminal using the same workspace. The project path alone cannot select a workspace. If your regular terminal uses a different workspace, add `-w NAME` immediately after `richi` in each command. In a chat, keep its existing binding. If your [client](#clients) supplies an explicit `--chat` argument, insert it immediately after `richi` on every call.

```sh
richi --project-path . checkpoint list task:EXAMPLE-17 --project demo --topic batch-size
richi --project-path . checkpoint resume task:EXAMPLE-17 --project demo
```

The `resume` response lists the rejection `batch-1` under `settled` as a constraint. The list of unfinished steps, `items`, can be empty. Check external references yourself. If `needs_recheck` is `true`, investigate the reason first.

```sh
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=2
richi --project-path . checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=4
```

| Conditions | Returned `action` | Next step |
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

For a [custom client](../skills/richi/references/CHECKPOINTS.md#other-clients), verify its registration with `richi skill-sources list` and check how the adapter handles `action` and `message`. Only built-in integrations appear in the installation status below.

1. **Check the installation.** Run `richi agents --status` and find your [agent ID](#clients). Look for `status` set to `configured` and `checkpoint_hooks` set to `remind` or `once`. If the mode is missing, check that the installed launcher lists `--checkpoint-hooks` in `richi setup --help`, even in dev mode. If the map says **Обновите хуки** (Update hooks), click **Обновить** on each affected row and review permissions again.
2. **Check the chat.** A saved mode alone cannot confirm delivery. In a new chat, ask the agent to verify the workspace with `richi chat current` and the project with `richi project check .` from the repository. Follow the [chat ID instructions](#clients). The client environment variable `RICHI_CHECKPOINT_HOOKS=off` silences both hooks and the rules hint.
3. **Check the result.** After the next planned test, ask the agent whether it received a reminder and what changed. For an important finding, ask it to save a checkpoint and [check the journal](#check). There is no need to rerun a trial to trigger a hook.

### When a reminder can be missing

- **Richi timed out.** The agent can keep working. If Richi has never verified the chat context, it skips the missed event. Otherwise the built-in handler can recover up to 8 signals from the last 10 minutes on the next event, without prompts, commands or output. The chat binding, agent, project, path, mode, task assignment and journal revision must still match. A delayed `Stop` never triggers a paid follow-up.
- **Unclear assignment.** Richi stays quiet if the chat has several assignments in this project or the owner cannot be verified. A chat with no assignment can still get a reminder. The agent can leave a short handoff in its reply. The hook cannot create a task.
- **This chat is part of a Richi scenario.** If the chat started a project or workspace scenario or holds an active step in it, ordinary chat prompts pause while that scenario runs or waits for input. The scenario has its own checkpoint requirements.

[Client events, limitations and other integrations](../skills/richi/references/CHECKPOINTS.md#ordinary-chat-events)
