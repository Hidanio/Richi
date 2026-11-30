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

## Find work

To recover the sequence of actions in a fresh chat, read the tracker history for the to-do or task ID. Results are newest first, with the recorded time, action and outcome. A task includes the history of its linked to-dos, back to capture, deferral and restoration. A promotion receipt identifies both endpoints. To follow just one thought, read its to-do ID. An existing task can have an empty tracker history. A delivery retry with the same request ID preserves the original time and appears once.

```sh
richi --project-path /work/demo tracker history task:EXAMPLE-17 --project demo
richi --project-path /work/demo tracker history todo:example --project demo --limit 25
```

A project's backlog includes tracked tasks awaiting selection or already planned. The `tasks` view includes existing tasks at any stage, and `all` also includes project to-dos. The default view is `todos`. Select a registered project for a strict scope. With a checked repository path, reads default to its project. For a workspace-wide read omit both path and project. An open or planned item can be found by ID regardless of its knowledge state.

```sh
richi --project-path /work/demo tracker list --project demo --view backlog --limit 25
richi tracker list --view backlog
richi tracker list --view all --query benchmark --limit 25 --offset 0
```

Continue with the returned `next_offset` while `has_more` is true. The result is a page of current rows. Concurrent edits can move items between pages. A backlog task describes intended work. Use its sources and later results when establishing what actually happened. [Entry cards](ENTRY_WRITE.md) · [Workspace selection](WORKSPACES.md)
