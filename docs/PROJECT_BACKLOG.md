# Project to-dos and the shared backlog

English | [Русский](PROJECT_BACKLOG.ru.md)

Proposal for Richi Platform 2.0. A project's **To-do** view captures ideas as they arise. The shared **Backlog** lists tasks the team has described and can pick up. Defining a task and starting work are separate decisions.

## From an idea to an outcome

| Where | Action | Result |
| --- | --- | --- |
| Project → To-do | **Add to-do** | A single line is enough, such as “I'd like an artifact store.” The deadline, assignee and track are optional. Creating a to-do from a task or benchmark saves a link back to it. |
| To-do card | **Create task** | The author describes the intended outcome. For example, “Let an agent save an experiment report and reopen it from the task in another chat.” The task enters the backlog as **Planned** and links back to the original idea. |
| Shared or project backlog | **Start work** | The same task moves to **In progress**. People and agents can see its context and eventually record the outcome. |

A well-defined task can go straight into the backlog. If a suitable task already exists, the author can link the to-do to it. Both directions preserve the path between the original observation and the task. Closing the work that prompted an idea leaves that idea available for triage.

## Two ways into the backlog

The proposed scope of the shared backlog is the current Richi workspace. It shows planned tasks across projects and identifies each task's project. Inside a project, **To-do** holds ideas to refine and **Backlog** shows the project's tasks. The project backlog is a filtered view of the shared list. Creating, editing or starting a task from either view acts on the same card.

**For people.** Pressing Enter in a single-line field saves a to-do. Choosing **Create task** pre-fills the project, wording and any known source. The author refines the expected outcome and saves the task to the backlog. Opening the original to-do now leads to the task and shows its state once work begins.

**For agents.** An agent asked to “remember the idea about storage” saves a to-do in one call and gets a stable reference. From a later chat it can find the item by its wording, turn it into a task or open the linked task. A retry after a lost response returns the same result. A person sees the changes on the project map.

## Place in Richi Platform

**Core** covers search, semantic ranking, optimization, briefs and planning in Richi. **Platform** covers the product tools around that work, including the backlog, artifact storage, analytics and scenarios. A roadmap for selecting and ordering those directions is a separate future tool in Platform 2.0.

Open PR #14 carries the `Platform` label and describes standalone tasks, explicit track membership and shared experiments. The same principle fits the backlog. A task can be defined before anyone selects a track, and it can link to an existing experiment as its source. [PR #14](https://github.com/Hidanio/Richi/pull/14) · [PR architecture decision](https://github.com/Hidanio/Richi/blob/47c2997009dabe6ca32e7cffb1ddfbeed2e127f0/docs/adr/001-tracks-and-research.md)

The Richi backlog can also hold Core work. For example, PR #43 on search could prompt the to-do “Measure semantic query memory and latency on a large index.” For PR #42 on briefs, an item could link to the separate experiment on using an example from an earlier task. Both PRs carry the `Core` label. [PR #43](https://github.com/Hidanio/Richi/pull/43) · [PR #42](https://github.com/Hidanio/Richi/pull/42)

## Checking a first version

1. An agent saves a standalone idea in project A. A person sees it in To-do. The shared backlog is still empty.
2. The person clarifies the expected outcome and creates a task. Both the shared backlog and A's backlog show the same planned task. Project B's backlog is empty.
3. Another agent follows the link from the to-do, starts work and records the result. The original item leads to the whole history. Retrying the action opens the existing task.
4. A closed task still links to the to-do it prompted. If that to-do was linked to existing work, the link leads straight to that task.
