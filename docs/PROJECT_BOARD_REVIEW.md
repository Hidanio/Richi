# Backlog review before implementing the board

30 November 2026. We reviewed the complete branch at `7107b39` against `main` at `02746c6`. All database experiments used synthetic data. The intended deployment is one person on one computer with multiple local agents and projects in one workspace. [Русский](PROJECT_BOARD_REVIEW.ru.md)

| Round | Evidence and decision |
| --- | --- |
| 1. Self-review | A canonical task belonged to A and B with tracker membership only in B. Workspace search labeled it as backlog work in A. The backlog in A was empty. An action on a global search result needs a project from its tracker memberships. |
| 2. Independent review | A reviewer opened a disposable database created by the artifact development branch at `229ceac`. Both branches had issued schema number 4. Migration reported that the database was current. Updating a title succeeded; updating a source failed because a tracker table was missing. |
| 3. Cross-review | Reviewers independently reproduced both findings. Task lists must keep their labels and actions in the correct project. The runtime must recognize the tracker layout before migration and ordinary writes. |
| 4. Critic | The initial release had no claim command, so two owners were a risk of the proposed per-project design. The browser already had a retry defect. An expired edit key discarded the request ID for a previous attempt whose acknowledgment had been lost. That attempt may have committed. |
| 5. Architecture review | One canonical board row represents each selected task. A transition, its assignment and its receipt commit together. Engineering states such as merged and released retain their existing meaning. Explicit completion moves a task to the last column. |
| 6. Architecture critic | In an A → B → A reassignment, the first instance of A can still know its chat name and read the latest revision. Release and completion require a private identifier for that particular claim as well as the observed revision. Public views, history and conflicts may show the assignee. |
| 7. Debate | Automatic expiry can interrupt a healthy long-running agent. A local operator can explicitly return abandoned work to planning after checking its revision. Another agent can then claim it. SQLite transactions provide one winner independently of the proposed longer-term writer service. |

The shared and project boards open the same task. A successful claimant receives a private claim ID. A conflicting claimant sees the current stage, owner and revision. An exact replay returns the original receipt, while a fresh read shows the current assignment. Completion records an outcome. Migrating the tracker’s schema 4 preserves its cards, links and receipts and creates an empty board.

## Implementation check

In one run, 16 separate CLI processes from distinct test chats claimed one shared task through two projects. One succeeded and the other 15 received conflicts naming its owner. The history contained one claim event. An open Chrome tab displayed the CLI assignment without a manual refresh. After the operator returned the task and it was claimed again, the superseded claimant could no longer complete it.

[Tracker guide](../skills/richi/references/TRACKER.md) · [Board transition tests](../tests/test_tracker_board.py) · [Migration tests](../tests/test_tool_schema.py) · [SQLite isolation](https://www.sqlite.org/isolation.html)
