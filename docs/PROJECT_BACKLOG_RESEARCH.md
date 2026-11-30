# Designing the Richi backlog and Kanban board

English | [Русский](PROJECT_BACKLOG_RESEARCH.ru.md) · 30 November 2026

**Recommendation for Platform 2.0.** Give the team three decisions. Capture a thought in the project's To-do view. Define the expected outcome to create a project task in the backlog. Select it for upcoming work to mark it Planned and put it on the board. Search and direct links can reach the task as soon as it exists. It appears on the default project graph when work starts.

## What other systems offer

The comparison uses first-party guides and project documentation from seven products. Each row covers one workflow. The final column is a proposal for Richi. The hands-on check below was run on Richi.

| Product | Documented behavior | Application to Richi |
| --- | --- | --- |
| Things | The Inbox accepts an unprocessed thought before it has a clear title. It can be reviewed later. | One line is enough for a project to-do. Ask for the expected outcome when turning it into a task. [Things Inbox](https://culturedcode.com/things/support/articles/4001304/) |
| GitHub Projects | A draft can become an issue from a table or board by choosing its repository. | **Create task** carries over the wording. The project is already known. Keep a link back to the original to-do. [GitHub Projects](https://docs.github.com/en/issues/planning-and-tracking-with-projects/managing-items-in-your-project/converting-draft-issues-to-issues) |
| Kanboard | Default columns are Backlog, Ready, Work in Progress and Done. Columns can be collapsed independently of their tasks. | Distinguish possible work from selected work. A list suits a long backlog and three columns suit the team's daily board. [Columns](https://docs.kanboard.org/v1/user/settings/) · [Board views](https://docs.kanboard.org/v1/user/boards/) |
| Jira Cloud | With the Kanban backlog enabled, teams refine the list separately. Moving a task to Selected for Development puts it on the board ahead of development. | **Plan** records a decision to pick up a task. A date and assignee can come later. [Jira Kanban backlog](https://support.atlassian.com/jira-software-cloud/docs/use-your-kanban-backlog/) |
| Linear | Workspace search includes backlog and completed issues. A separate search narrows the contents of the current board. | Label the actions **Search tasks** and **Filter board**. Show project and status in results and open an exact ID directly. [Linear search](https://linear.app/docs/search) |
| Obsidian | Filters control graph visibility. A local graph shows the active note's connections to a chosen depth. | Keep a **Links** section on a plan hidden from the overview. Let a reader open its immediate neighborhood from search. [Obsidian graph](https://help.obsidian.md/plugins/graph) |
| Beads | The agent-oriented tracker distinguishes `discovered-from` and `blocks`. Its CLI provides JSON output and an atomic operation to claim a specific task. | Distinguish why a task exists from what prevents it from starting. When two agents try to pick it up simultaneously, one gets the assignment and the other receives the current state. [Beads](https://github.com/gastownhall/beads) · [CLI reference](https://github.com/gastownhall/beads/blob/main/docs/CLI_REFERENCE.md) |

### Why start with a list for the backlog?

Kanboard can put the entire queue in the first column. Jira can show only selected work on the working board. The latter fits Richi's shared backlog, which can grow after each agent conversation across multiple projects. The daily board answers what the team has chosen, what it is working on and what it has finished. During planning, show the backlog beside the board and move selected tasks into its first column. Moving a task updates the same card. [Kanboard](https://docs.kanboard.org/v1/user/settings/) · [Jira](https://support.atlassian.com/jira-software-cloud/docs/use-your-kanban-backlog/)

### Visibility in a Richi search example

After working on search, someone might save “Check this with a large index.” With an observable outcome such as “Measure peak query memory and latency and attach the report,” it becomes a Richi project task. The backlog lists it and a search for index memory or the task ID can find it. **Plan** puts it on the board. **Start work** shows it on the project graph. The originating PR is available throughout, and the same trail can later lead to the report. This is a possible follow-up to an open measurement in the PR. [PR #43](https://github.com/Hidanio/Richi/pull/43)

## What Richi can reuse

- **Storage.** Tasks already have stable IDs, project membership, history and separate `work_state` and `knowledge_state` fields. The graph registers a node when an entry is created. For a first version, record tracker membership and role (to-do or task) explicitly. A tracked task with an empty `work_state` can represent unselected backlog work. The existing `planned` state can represent selection. Older entries with empty states retain their meaning. Create the task and its origin link in one retry-safe transaction. [Entry schema](../src/richi/schema.sql) · [Graph schema](../src/richi/graph_schema.sql)
- **Search.** At the reviewed base `02746c6`, browser search scans loaded nodes and graph export has limits. Task search should query storage with strict project scope, pagination and exact-ID lookup. A hypothesis about a future outcome can be found as a plan and shown with its state. Confirmed-knowledge retrieval keeps its existing semantics. [Map search and rendering](../src/richi/map.html) · [Graph export](../src/richi/graph.py) · [Filter scope](../skills/richi/references/QUERY_TOOLS.md)
- **Graph.** Richi's top-level overview shows projects. Inside a project, show started tasks and tasks with results by default. Offer a **Planned** link on the source card with a count of connected plans. Opening it reveals them in context. Select eligible nodes before applying the map limit. Draw stored edges between visible endpoints. A hidden intermediate node never implies a direct edge. [Visible nodes](../src/richi/map.html) · [Edge context and provenance](../src/richi/graph_view.py)

**Controlled check.** Three synthetic tasks in a disposable store shared a title and the `planned` work state. Project A held one `confirmed` and one `hypothesis` task. Project B held one `confirmed` task. Default recall with project A preferred returned both confirmed tasks, including B's. Including hypotheses returned all three. A strict metadata query for A including hypotheses returned exactly A's two tasks. This checks scope. The proposed text ranking and board still need a usability evaluation. [Fixture](../tests/test_recall.py) · [Strict queries](../src/richi/query_tools.py)

### Does this need a separate graph database?

For Platform 2.0, pilot one SQLite database per workspace. `entries` holds the task, `entry_projects` records its membership, `graph_nodes` provides a reference to the existing record, and `graph_edges` stores explicit links. This design allows a state change and its origin link to be written in one transaction. Another store would introduce a synchronization step that could fail. Revisit the engine if a representative workspace exposes a measured latency or traversal-depth problem. [Task schema](../src/richi/schema.sql) · [Nodes and edges](../src/richi/graph_schema.sql)

**Concurrent agents.** The follow-up study tested 1–32 local processes and read fixtures up to 100,000 tasks. It recommends one local writer per active workspace, version checks on conflicting commands and type-specific graph queries. It also defines when to reconsider PostgreSQL or a dedicated graph engine. [Storage architecture and measurements](TRACKER_STORAGE_ARCHITECTURE.md)

**Compatibility check.** In a second disposable database, a new idea entry was linked to a pre-existing `in_progress` task. Reading the full task after the new edge was written returned an identical card, the project still had one task, and querying neighbors at either endpoint returned the same directed edge. This tests storage and navigation. Board actions and atomic promotion are proposed work. [Graph operations](../src/richi/graph.py)

## Pilot

Give a person and an agent a project with a standalone idea, a planned task, a blocking dependency and a completed experiment. Have them turn the idea into a task, select it for the board and find the planned task from a fresh chat while plans are collapsed on the map. Ask them to trace its origin to the experiment and identify the blocking dependency separately. Record duplicate tasks, out-of-project results and any instance of mistaking a plan for an observed outcome. Use the results to decide whether revealing related plans on demand is sufficient. [Proposed states and acceptance checks](PROJECT_BACKLOG.md)
