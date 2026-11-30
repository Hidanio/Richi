# Project to-dos and the shared backlog

English | [Русский](PROJECT_BACKLOG.ru.md)

Proposal for Richi Platform 2.0. A project's **To-do** view captures ideas as they arise. The shared **Backlog** lists tasks defined for projects. Selected tasks appear on the **Board**. The proposed transitions draw on seven products and a search check with synthetic tasks. [Research](PROJECT_BACKLOG_RESEARCH.md)

**Implementation sequence.** The delivery plan connects each product pattern to a design choice, a release stage and an acceptance scenario. [Implementation plan](PROJECT_BACKLOG_PLAN.md)

## From an idea to an outcome

| Where | Action | Result |
| --- | --- | --- |
| Project → To-do | **Add to-do** | A single line is enough, such as “I'd like an artifact store.” The deadline, assignee and track are optional. Creating a to-do from a task or benchmark saves a link back to it. |
| To-do card | **Create task** | The author describes the intended outcome. For example, “Let an agent save an experiment report and reopen it from the task in another chat.” The task belongs to the project, enters the backlog with the **Backlog** status and links back to the original idea. |
| Shared or project backlog | **Plan** | The team selects the task. The same card appears in the **Planned** column on the board. A date is optional. |
| Board | **Start work** | The task moves to **In progress** and appears on the default project graph. Once the work is complete, the team records the result and closes the task. |

A well-defined task can go straight into the backlog. If a suitable task already exists, the author can link the to-do to it. Both directions preserve the path between the original observation and the task. Closing the work that prompted an idea leaves that idea available for triage.

## Two ways into the backlog

The proposed scope of the shared backlog is the current Richi workspace. It shows tasks awaiting a start across projects, each with its project and its Backlog or Planned status. Inside a project, **To-do** holds ideas to refine and **Backlog** shows the project's tasks. The project backlog is a filtered view of the shared list. Creating, editing or starting a task from either view acts on the same card.

**For people.** Pressing Enter in a single-line field saves a to-do. Choosing **Create task** pre-fills the project, wording and any known source. The author refines the expected outcome and saves the task to the backlog. Opening the original to-do now leads to the task and shows its state once work begins.

**For agents.** An agent asked to “remember the idea about storage” saves a to-do in one call and gets a stable reference. From a later chat it can find the item by its wording, turn it into a task or open the linked task. A retry after a lost response returns the same result. A person sees the changes on the project map.

## What people and agents see

| Stage | Where to find it | On the graph of an open project |
| --- | --- | --- |
| Idea | Project To-do and idea search | On request from the source card |
| Defined task | Shared and project backlog, task search and direct link | On request from a card or search |
| Planned | Backlog with selection shown, first board column and search | On request from a card or search |
| In progress or finished | Board, search, task card and history | Visible by default with available links |

**Board.** Use three columns — Planned, In progress and Finished. Claiming, releasing or finishing a task updates its board column automatically. Show a blocker at the stage where it arose. The card retains the precise implementation, merge or release state. The final column requires explicit closure. The workspace board has a project filter.

**Search and graph.** **Search tasks** searches the current workspace or strictly within a selected project. **Filter board** narrows the work already selected. Search opens a planned task even if its node is absent from the loaded graph. The card shows recorded links, including its originating to-do or blocking task where applicable. **Show links** temporarily reveals its local neighborhood. Returning to the overview restores the ordinary filter.

## Connecting existing tasks

Use the current workspace's SQLite store. An idea is a separate project entry with a to-do role. **Create task** creates an ordinary Richi task with a stable ID or links the idea to an existing project task. Origin and blocking dependencies have distinct relationship types. Adding a card to the board uses the same task ID. Linking work already in progress preserves its state, history, PRs and experiments. Task search includes previously recorded project tasks, including planned ones.

## Place in Richi Platform

**Core** covers search, semantic ranking, optimization, briefs and planning in Richi. **Platform** covers the product tools around that work, including the backlog, artifact storage, analytics and scenarios. A roadmap for selecting and ordering those directions is a separate future tool in Platform 2.0.

Open PR #14 carries the `Platform` label and describes standalone tasks, explicit track membership and shared experiments. The same principle fits the backlog. A task can be defined before anyone selects a track, and it can link to an existing experiment as its source. [PR #14](https://github.com/Hidanio/Richi/pull/14) · [PR architecture decision](https://github.com/Hidanio/Richi/blob/47c2997009dabe6ca32e7cffb1ddfbeed2e127f0/docs/adr/001-tracks-and-research.md)

The Richi backlog can also hold Core work. For example, PR #43 on search could prompt the to-do “Measure semantic query memory and latency on a large index.” For PR #42 on briefs, an item could link to the separate experiment on using an example from an earlier task. Both PRs carry the `Core` label. [PR #43](https://github.com/Hidanio/Richi/pull/43) · [PR #42](https://github.com/Hidanio/Richi/pull/42)

## Checking a first version

1. An agent saves a standalone idea in project A. A person sees it in To-do. The shared backlog is still empty.
2. The person clarifies the expected outcome and creates a task. The shared backlog and A's backlog each show the task once. A's search opens it by ID and by text. The board and B's backlog are empty.
3. An agent selects the task. It appears on the board with its original ID. The project graph hides it by default, but search can open its links. Starting work reveals it on the default graph. After closure, search and the original to-do lead to its result.
4. A closed task still links to the to-do it prompted. If that to-do was linked to existing work, the link leads straight to that task.
5. Retrying promotion after a lost response leaves one task. If a person and an agent both try to take it at once, both see a consistent result with one assignee.
