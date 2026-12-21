# Richi development

Use branch names with underscores, such as `audit_fixes_bilingual_docs`, without
the `codex/` prefix.

Develop the implementation in `src/richi/` and the distributable agent skill in
`skills/richi/`. Keep what is particular to one agent (how to recognize
it, which folders it reads, which folder layout and which opt-out rule apply) in
the registry `src/richi/agents.py`; rules, the skill catalog and the map handle
any agent it lists, so supporting another agent means adding one entry there
plus its setup in `launcher/richi_launcher/` if Richi installs an integration
for it. The registry names a layout and an opt-out rule; `skill_catalog.py`
implements each of them once, for every agent that names it, and the map labels
a skill source by its key. Every agent the launcher connects
(`agent_adapters.AGENTS`) must be a built-in agent, which a test checks; a
built-in agent that Richi installs no integration for has no connection state.
Users adjust built-in agents and describe their own with `richi skill-sources`
or the map's Agents tab; those settings layer on top of the built-in entries
and never replace them. Installed skills are local deployment copies (with dev
on, managed skill links point to this checkout); update and review their source
here first. Use the installed `richi` CLI for all local
operations; do not add wrappers for the former standalone Python scripts.

The runtime targets Python 3.9+ on macOS and Linux and uses the standard library.
Install a fixed package into a dedicated virtual environment: upgrade pip with
`python -m pip install --upgrade pip`, then run `python -m pip install .`.
The installed launcher in `launcher/richi_launcher/` selects the runtime before
importing it. Configure the checkout with
`richi config set development.source /path/to/Richi`, then `richi config set dev true`.
The same configuration selects development sources for CLI, agents, and map,
and `config set dev` also moves the managed agent skill links, which are
user-wide; `richi config set dev false` restores the installed package and skills
without changing data.
Ordinary `src/richi/` edits take effect on the next CLI call and reload the running
map. In an agent chat, help pages (`richi help`, `--help`) and `--version` come
from the installed release; check help edits with
`python scripts/check_cli_docs.py` and the tests, or ask the human to view them
in a terminal without a chat ID.
Launcher changes require reinstalling the package. Use `richi config show`
to inspect the selected runtime. For an isolated module invocation use
`python -I -m richi` with the installation's Python.

Install test-only dependencies with `python -m pip install -r tests/requirements.txt`.
Run `python scripts/check_cli_docs.py`,
`python -m unittest discover -s tests -v` and `python evals/evaluate_recall.py`.
CI fails unless every command, subcommand and option has help text and a page
that renders, every command has a runnable example and a guide whose English
and Russian versions show it in code, every top-level command is in one
`richi help` group, and every command is in the agent catalog or in
`capabilities.UNCATALOGED` with a reason. Documented `richi ...` lines must
parse, and `richi help` and `capabilities describe` references must exist.
Launcher commands are declared only by the launcher; the runtime lists them in
`cli_parser.LAUNCHER_COMMANDS`. A dev runtime formats help with the installed
launcher's `help_format`: list each name it uses in `cli_help.NEEDS`, and raise
`API` for a changed behavior or signature. Run
installed-package checks in a disposable virtual environment with the current
checkout installed normally, so they test the proposed version rather than a
previous fixed installation. Tests and public evaluations use disposable stores
and synthetic repositories; they must not depend on personal memory. Test
schema changes against a copy: selecting a runtime never migrates SQLite
automatically. Stores upgrade forward only: a new schema need not be readable by
earlier releases, and `migrate` backs the store up before it changes anything
(`docs/UPDATES.md#forward-only`).

For authorized work with an existing workspace, use the `richi`
skill and inspect `richi config show` to resolve its location. Search relevant
records before repeating investigations (rechecking `needs_recheck` items);
preserve evidence, scope, historical qualifications, and optimistic concurrency
when recording outcomes. When writes are authorized on schema 7+, publish plans,
review reports, experiment summaries, and reproducible measurements to Richi
with `richi artifact put` (mirroring local UI preview files only alongside the
canonical Richi copy), and track temporary experiment files or linked Git
worktrees with `richi cleanup start`. Code and external task systems remain
authoritative for current state. Follow the user's standing rules and explicitly
authorized scenarios. For a selected board task, load its local instructions
after claiming it and on resume or switch with
`richi --project-path PATH rules show --task TASK --revision N --claim-id CLAIM_ID`.
Apply `task_rules.rules` only for the verified active assignment. Recheck after
adding rules, before consequential actions and before finishing. For a nonempty
set, pass `task_rules.finish_token` to `tracker finish` as `--task-rules-token TOKEN`.
On `task_rules_changed`, reread the rules and recheck the result before retrying.
Stop applying the rules on switch, release, requeue or finish. Card text and
`rules task-review` are for reference only.

Keep SQLite stores, backups, captured Git bytes, private evaluation corpora,
local configuration, credentials, and runtime files outside committed source.
Public examples must be synthetic. Preserve copyright and licensing attribution.

In Cursor, use the exact `--chat cursor:<id>` from this conversation's
`sessionStart` hook for every Richi call, including the first. If the ID is
unavailable, wait for it before calling Richi. Codex supplies `CODEX_THREAD_ID`.
Antigravity supplies `ANTIGRAVITY_CONVERSATION_ID` (used as `antigravity:<id>`)
and `ANTIGRAVITY_AGENT=1`; pass `--chat antigravity:<id>` to delegated subagents
that share this chat's confirmed workspace, and in any delegated subagent or
unattended run without an explicit `--chat` skip Richi startup checks and
workspace access.
Claude Code supplies `RICHI_CHAT_ID` or an explicit ID in its hook output.
At startup, resume, and compaction, inspect `richi chat current --with-rules PATH`
(`--with-rules` alone if workspace-wide, or plain `richi chat current` when this
session's hook already preloaded the active project's rules) and `richi workspace list`
before workspace access. If unbound and the human has not explicitly selected a workspace
in this chat, ask whether to use the current CLI workspace or a chat-only
override and continue independent non-Richi work while waiting. After the answer,
`richi chat bind --current --with-rules PATH` or
`richi chat bind NAME --with-rules PATH` saves that choice (omit `--with-rules`
when `initialized: false`, running `richi init` first when writes are authorized
and then loading rules with `richi rules show` or
`richi --project-path PATH rules show`); apply `rules_context`
(`rules`, `use_skill`, `scenario`, `writing_skill`, `active_scenarios`, `preference_review`),
fall back to `rules show` on `rules_problem`, and reuse the binding in later turns.
A global CLI switch does not redirect
the chat; only an explicit human request permits `chat bind NAME --replace`.
Custom integrations must supply a stable `RICHI_CHAT_ID` or `--chat ID`.
Do not bypass a binding by changing/unsetting the chat ID or storage selectors.

For repository work run `project check PATH` (adding `--id PROJECT` when
verifying an expected ID), then place global `--project-path PATH` before
project-scoped subcommands to validate membership again.
Workspaces isolate memory, rules, tasks, scenarios, and artifacts, not shared source files. `project scan ROOT`
previews discovery; --apply registers a complete conflict-free result atomically.
Never copy another workspace's knowledge without a specific request.

Use synthetic homes/registries in tests, clearing inherited chat IDs and agent markers in tests
that are not exercising chat behavior. Test same-project isolation and worktrees.
