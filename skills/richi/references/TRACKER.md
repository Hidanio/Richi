# Project to-dos and backlog

English | [Русский](TRACKER.ru.md)

Capture a thought when it occurs. Give it an expected outcome when it is ready to become a project task. Each task has one ID across project and workspace views.

## Capture a thought

After the workspace and repository check in the skill, use the registered project ID and its path. A title is enough. If the user gives a source, or the thought came from the open task, pass its existing graph reference or HTTP(S) URL.

```sh
richi --project-path /work/demo tracker capture "Keep benchmark reports" --project demo --request-id capture-demo-1
richi --project-path /work/demo tracker capture "Compare memory across runs" --project demo --source entry:task:EXAMPLE-17 --request-id capture-demo-2
richi --project-path /work/demo tracker list --view todos --project demo
```

Use a fresh request ID for each intended change. Save it before sending the command. If a reply is lost, retry with the **same ID and arguments**. Reusing the ID with a different payload is an error. Use the IDs returned by capture or list in subsequent commands. `todo:example` below stands for a returned ID.

## Review a to-do

To set a thought aside, defer it. Restore returns it to the open list. Both operations keep the same to-do and its source.

```sh
richi --project-path /work/demo tracker defer todo:example --project demo --request-id defer-demo-1
richi --project-path /work/demo tracker list --view deferred --project demo
richi --project-path /work/demo tracker restore todo:example --project demo --request-id restore-demo-1
```

When the user wants a task, check for an existing one in the project. If one fits, link it by its exact ID. Otherwise, describe the expected result and create a new task from the to-do. Choose one of the two promotion commands for a given to-do.

```sh
richi --project-path /work/demo tracker list --project demo --view tasks --query benchmark
richi --project-path /work/demo tracker promote todo:example --project demo --task-id task:EXAMPLE-17 --request-id link-demo-1
richi --project-path /work/demo tracker promote todo:example --project demo --outcome "Open the saved report from a second chat" --request-id promote-demo-1
richi --project-path /work/demo tracker list --project demo --view promoted
richi --project-path /work/demo tracker list --project demo --view promoted --task-id task:EXAMPLE-17
```

A newly created task points back to its to-do through `originated_from`. When attaching an existing task, the to-do points to it through `linked_to_task`. This preserves the existing task's origin and recorded work state. Use the resulting task ID to open its full card and history. If the work is already defined, add it directly with a title and expected outcome.

```sh
richi --project-path /work/demo tracker add "Measure index memory" --project demo --outcome "Attach a peak-memory report for the benchmark corpus" --request-id add-demo-1
richi --project-path /work/demo entry get task:EXAMPLE-17 --history
```

## Work on the board

The board uses schema 5. A project has three columns: Planned, In progress and Done. The project and workspace lists use one task ID, owner and board revision, including for a task that belongs to several projects. The backlog also shows the tasks selected for Planned. The board stage tracks a work assignment. A task's technical work state can independently record implementation, merge or release.

The `tasks` and `all` views show the current assignment in every project the task belongs to. To claim it or change its stage, use a project whose board includes it.

When asked to pick up a board task, read the planned queue and run `tracker claim` before starting work. A successful claim assigns your chat and moves the card to In progress in the same operation. On conflict, read the current assignment and leave an occupied task to its owner. A successful `tracker finish` with a result moves the card to Done. Use `tracker release` to return it to Planned. If an idea comes up during the work, pass the current task reference to `tracker capture --source`. The idea appears in the project's to-do list with its task context.

```sh
richi --project-path /work/demo tracker plan task:EXAMPLE-17 --project demo --request-id plan-demo-1
richi --project-path /work/demo tracker list --view planned --project demo
richi --project-path /work/demo tracker claim task:EXAMPLE-17 --project demo --revision 1 --request-id claim-demo-1
richi --project-path /work/demo tracker list --view in_progress --project demo
```

Use the actual task revision from the list. The launcher supplies the identity of the bound chat to every command. The board shows it as `chat:<chat ID>`, or `human:local` for a person working in a regular terminal or an editable map. A successful claim returns a private `claim_id` and the new revision. Keep these with the original request key for this assignment. The public board shows the owner and revision.

Use **finish** with the actual result, or **release** to let someone else take the task. The following commands show the two alternatives for the same example assignment. Substitute the private ID and revision from your claim receipt.

```sh
richi --project-path /work/demo tracker finish task:EXAMPLE-17 --project demo --revision 2 --claim-id CLAIM_ID --result "Attached the peak-memory report" --request-id finish-demo-1
richi --project-path /work/demo tracker release task:EXAMPLE-17 --project demo --revision 2 --claim-id CLAIM_ID --request-id release-demo-1
richi --project-path /work/demo tracker list --view done --project demo
```

If a reply is lost, retry the original command with the same arguments and request ID. Its receipt describes the original result. Read the current board row before resuming work. If another owner has taken over, stop acting on the previous assignment. When an owner disappears, the local operator can read the current revision and explicitly return the task to Planned. This action expires the old claim and records the recovery in the task history.

```sh
richi --project-path /work/demo tracker requeue task:EXAMPLE-17 --project demo --revision 2 --request-id recover-demo-1
```

## Find work

To recover the sequence of actions in a fresh chat, read the tracker history for the to-do or task ID. Results are newest first, with the recorded time, action and outcome. A task includes the history of its linked to-dos, back to capture, deferral and restoration. A promotion receipt identifies both endpoints. To follow just one thought, read its to-do ID. An existing task can have an empty tracker history. A delivery retry with the same request ID preserves the original time and appears once.

```sh
richi --project-path /work/demo tracker history task:EXAMPLE-17 --project demo
richi --project-path /work/demo tracker list --view all --source entry:task:EXAMPLE-17 --project demo
richi --project-path /work/demo tracker history todo:example --project demo --limit 25
```

A project's backlog includes tracked tasks awaiting selection or already planned. The `tasks` view includes existing tasks at any stage, and `all` also includes project to-dos. The default view is `todos`. Select a registered project for a strict scope. With a checked repository path, reads default to its project. For a workspace-wide read omit both path and project. An open or planned item can be found by ID regardless of its knowledge state.

```sh
richi --project-path /work/demo tracker list --project demo --view backlog --limit 25
richi tracker list --view backlog
richi tracker list --view all --query benchmark --limit 25 --offset 0
```

Continue with the returned `next_offset` while `has_more` is true. The result is a page of current rows. Concurrent edits can move items between pages. A backlog task describes intended work. Use its sources and later results when establishing what actually happened. [Entry cards](ENTRY_WRITE.md) · [Workspace selection](WORKSPACES.md)

## Project page

Open a project on the map and choose **Open project page**. Overview links to To-do, Backlog, Board and Knowledge. The project catalog searches its materials, concepts and tools. Filter by type or hypothesis and open a result to read its sources. The map groups large project neighborhoods and lets you expand the original connections.

The board shows the first two tasks awaiting planning above the three execution columns. Open the full backlog to see the rest. Expand **Workspace agents** to see detected integrations and custom agents. Each occupied task shows the actual claiming chat. Use **Capture a task thought** on a task card to save a sticker with its origin. After promotion you can navigate both to the original task and to the destination task.

The browser keeps unfinished thoughts in the current tab, with their project and original task. If the tab reports a storage problem, copy the text before reloading. When the browser says a command could not be sent, free up tab storage and submit it again.
