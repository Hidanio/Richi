# Project backlog

English | [Русский](PROJECT_BACKLOG.ru.md)

**Proposal.** Name the project section **Backlog** and its quick action **Add to backlog**. A team can save an idea, a research question, or a fully described task it wants to return to.

## From an idea to active work

Suppose someone says, “I'd like a separate artifact store.” That sentence is enough to add an item to the project backlog. Details can come later. A source, parent task, track, deadline and assignee are all optional.

If an idea comes up while working on a task, **Add to backlog** on that task fills in the source link. The author can add the observation that prompted the idea. The source task then shows the ideas it prompted, and each item leads back to its origin. Closing the source task preserves that link.

| View | Question it answers |
| --- | --- |
| Backlog | What would we like to do or explore? An idea for a store and a fully specified benchmark can sit alongside each other. |
| Roadmap | Which directions or outcomes have we chosen, and in what order do we intend to pursue them? A selected item can appear here before development starts. |
| Tasks | What work have we taken on, and what came of it? A task holds the context someone needs to carry the work forward. |

The proposed action **Start work** creates a linked task or lets the user select an existing one. The original wording and its sources stay accessible in both directions. The roadmap and track are optional. A team starting work immediately can create a task directly.

## Motivation in Richi

- **Search.** The merged PR left peak memory and semantic query latency on larger stores open for measurement. “Measure query memory and latency on a large index” is ready to go into the backlog. The PR link explains why the benchmark is needed. [PR #43](https://github.com/Hidanio/Richi/pull/43)
- **Briefs and plans.** The merged change asks for an observable check in a plan. The authors separated out an experiment on adding an example from an earlier task to the brief. Once that experiment is underway, the backlog item can link to the existing work. [PR #42](https://github.com/Hidanio/Richi/pull/42)

## Checking a first version

1. In an empty project, add “Artifact store” as a single line. The item appears in the backlog and the active task list stays empty.
2. From a benchmark result, add “Check cold starts.” Close the source task. From the backlog item, open the original result and follow its link back to the item.
3. Choose **Start work** on the first item. From the task, find the original idea. Reopening the backlog item leads to the task already created.
4. For the second item, link an existing benchmark task. The task list shows one copy of that task.
