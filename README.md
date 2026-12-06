# Richi

English | [Русский](README.ru.md)

**Engineering memory for AI agents.**

Richi turns individual tasks into accumulated engineering experience. It stores
project decisions, investigations, mistakes and knowledge so agents can use them
in later work.

Human time and attention are limited. Work can be shared among agents, but they
need memory, context and an understanding of how tasks relate. Richi preserves
that context together with sources and the conditions under which knowledge applies.

<a id="что-сохраняет-richi"></a>
## What Richi stores

- Project thoughts and backlog tasks, with assignments and results on the [project board](skills/richi/references/TRACKER.md).
- Task outcomes, decisions, investigations and failed attempts.
- Definitions and technical concepts scoped to a project and context.
- [Tools](docs/TOOLS.md), practical recipes, configurations and linked project tasks.
- Explicit links between knowledge, components and projects.
- Source references and code revisions that support conclusions.
- [Standing rules](skills/richi/references/RULES.md) the user sets for a
  workspace or one project; agents load them in every chat and follow them. A
  rule may name the skill to use, for every agent or
  [one per agent](skills/richi/references/AGENT_SKILLS.md), or recommend a
  scenario; the map's Rules and Agents tabs edit rules and the agents' skill
  sources.
- [Scenarios](docs/SCENARIOS.md): reusable multi-step agent procedures with
  verified step reports, human gates, run history, finding triage, and visual
  editing on the map's Scenarios tab.

The implementation uses SQLite, text search, a relationship graph, an interactive
map and Git sources with history and revision comparison. Source checks help
identify code changes; matching bytes alone do not establish that a conclusion
is correct or that a release has shipped.

<a id="быстрый-старт"></a>
## Quick start

Richi is under active development. The standalone distribution includes the CLI,
SQLite store, Git navigation, local map and a portable agent skill. Supported
platforms are **macOS or Linux with Python 3.9+**. Code history features require
Git. The `richi use` menu provides quick workspace selection. An MCP server is
not included in this distribution yet.

The example connects Codex. For Claude Code, replace `codex` with `claude`.

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent codex --yes
```

Local Cursor Agent requires Richi 1.2.0 or later, and Antigravity requires 1.2.2
or later. To check the latest stable installer, replace
`--agent codex --yes` in the command above with `--help`. If the agent list
includes `cursor` or `antigravity`, run the command with `--agent cursor --yes`
or `--agent antigravity --yes`. If your agent is missing from the published
installer, [install Richi from source](docs/INSTALLATION.md).

The installer downloads a stable release from GitHub. Open a new chat in the
selected agent to choose its workspace and a new terminal to run `richi`.
Installation requires curl and Python with venv, ensurepip and sqlite3.
[Connect an existing installation or recover one](docs/SETUP.md).

For stable releases, use `richi update check`, `richi update apply` and
`richi update rollback`. Updates retain the previous version, dev settings and
workspace data. Enable background checks explicitly with
`richi update auto enable --interval 6h`; inspect results with
`richi update auto status`. This only records release availability. Automatic
installation is off by default; add `--install` to `auto enable` to authorize it
separately. See [updates](docs/UPDATES.md) and [releasing](docs/RELEASING.md).
For a first trial with colleagues, use the [installation and two-chat test](docs/TESTING.md).

For development, set the source checkout and enable the shared dev mode:

```sh
richi config set development.source /path/to/Richi
richi config set dev true
```

The CLI, agents and map use the checkout's runtime. Agents connected by
`richi setup` read its skill from `skills/richi`, or from `skills/project-memory`
when the rollback release or a pinned checkout requires the old name. The CLI picks up
changes on its next invocation; the map reloads its server after source changes.
Refresh the browser page to update the interface. Use `richi config set dev false`
to return to the installed version. Both modes share settings and the knowledge
database within the selected workspace. Launcher changes still require
reinstallation. See the [installation guide](docs/INSTALLATION.md).

Run `richi` for a short overview of the most common commands, `richi help` for
every command grouped by purpose, and `richi help COMMAND` for a command's options
and examples; `richi help start` walks through the first steps. See
[built-in help](docs/CLI.md#справка).

For a new installation, `init` creates an empty database in the user data
directory, outside the source checkout. Examples do not preload an encyclopedia:
users or agents add knowledge as they work. Richi does not read chats, issue
trackers or repositories in the background.

**If you already have a database**, configure its path first and run `richi check`.
Standalone installation does not move or replace existing memory. The
[migration guide](docs/MIGRATION.md) covers moving data, shortcuts and agent
instructions to direct `richi` invocation.

<a id="рабочие-области"></a>
## Workspaces

Each workspace groups projects and keeps their knowledge in a separate database.
The same repository can belong to several workspaces with independent memory.
An existing default database remains in `default`.

```sh
richi workspace create work
richi -w work init
richi -w work project add /path/to/service-example
richi use work
richi map
# Quick selection in a terminal:
richi use
```

In Cursor the agent adds the `--chat` argument supplied by this chat's
`sessionStart` hook to each Richi command. In a new chat, the agent asks once whether to use the current CLI workspace or
another workspace for that chat. `richi chat bind --current` saves the current
choice; `richi chat bind NAME` selects a chat-specific workspace. Later changes
through `richi use` do not redirect the chat. A detected unbound chat cannot
access memory.

Preview repository discovery with `richi project scan PATH`, then register the
found projects with `--apply`. `richi status` shows the chat context, workspace,
runtime and current directory's project membership; `richi status --projects`
checks registered paths. Before workspace selection, the chat receives only a
prompt to choose one. See the [workspace guide](docs/WORKSPACES.md) for isolation,
shared repositories and settings.

<a id="настройка-и-работа-агента"></a>
## Agent setup and workflow

- [Installation and configuration](docs/INSTALLATION.md): database, data directory,
  map port, environment variables and invocation from different directories.
- [Commands and data formats](docs/CLI.md): search, recording outcomes, the graph,
  definitions, source checks and manual maintenance.
- [Richi skill](skills/richi/SKILL.md): retrieving context and
  accumulating engineering knowledge with sources, history and concurrency checks.
- [Compact agent output](docs/COMPACT_OUTPUT.md): `--compact-json`, progressive
  loading of instructions and measured limits of token savings.
- [Discovery and batch retrieval](skills/richi/references/RETRIEVAL_TOOLS.md):
  short `discover` cards and complete records through `fetch`.
- [Metadata without loading cards](skills/richi/references/QUERY_TOOLS.md):
  `query count`, `exists`, `facets`, `select`; operation catalog: `capabilities list`.
- [Search index setup](skills/richi/references/SEMANTIC.md#opting-in). Open the gear in the top-right corner of the map to build or refresh this workspace’s exact-search and semantic indexes.
- The map setting **Настройки → Технические тексты** (Settings → Technical writing) selects the workspace’s default skill for reports, plans, documentation, code comments and docstrings. The built-in `engineering-writing` includes English and Russian guides. Comments follow the codebase’s language conventions unless you request another language. The current request and applicable standing rules take precedence. You can select an installed skill or turn the preference off.
- [Punisher in map settings](skills/richi/references/DIAGNOSTICS.md#map-punisher). The visible map checks the workspace weekly by default. Choose a different interval or run a check now in Settings → Maintenance → Punisher. [Sanitizer](skills/richi/references/SANITIZER.md#map-sanitizer) in the same group monitors disk space and experiment leftovers. Open the notification to see the report and copy an agent prompt for the findings.
- [Composed filters and indexed search](skills/richi/references/FILTERS.md):
  strict `--where` filters and explicit construction of a derived index.
- [Token and context measurements](docs/AGENT_WORKFLOW_EVAL.md): comparing built-in
  operations with card reads and working Python scripts.
- [Semantic recall evaluation](docs/SEMANTIC_RECALL_EVAL.md): held-out results for multiple query formulations,
  local embeddings and stored questions.
- [Storage growth and index maintenance](docs/STORAGE.md): current records,
  history and files; preview and backup before optimization.

To connect another local client, open the `richi agents` menu in a terminal.
For other agents, copy the entire `skills/richi` directory and configure
access to the installed CLI. Scope memory authorization in agent/project
instructions. See [setup](docs/SETUP.md) and the
[agent integration example](docs/INSTALLATION.md#подключение-агента).

The database, backups, local Git snapshots and configuration belong to the user
and are not part of the repository. Public tests use synthetic data; real work
records and private evaluation sets are not published.

## Documentation languages

Guides and skill references are available in English (`*.md`) and Russian
(`*.ru.md`), with a language link at the top of each page. Command names, API
fields and examples retain their technical spelling. The installed skill entry
point remains `SKILL.md`; `SKILL.ru.md` is its reference translation, not a second
skill. Repository `AGENTS.md` remains the agent instruction entry point. The
original English license is authoritative; its explanatory guide is bilingual.

<a id="лицензия"></a>
## License

Richi is source-available under the [Richi Source-Available License 3.0](LICENSE.md).
Individual developers and specialists can use it for free on their own personal
or employer-provided machines — for personal projects, study, nonprofit work,
client consulting, or internal engineering work, including when building
commercial software. Using Richi with cloud AI agents such as Codex or Claude
Code is also free. Colleagues at a company may each install Richi independently
for their own work.

A paid plan or prior written permission is required to:

- share a knowledge store in a team or synchronize stores across people;
- give colleagues access to your Richi through a bot, API, or MCP endpoint;
- run Richi on a shared server, in CI of a team project, or under a service account;
- install or administer Richi centrally for a team or company;
- sell, host, or bundle Richi in a commercial product or service.

See the [license](LICENSE.md) and [examples](LICENSING.md).

<a id="участие"></a>
## Contributing

Pull requests are welcome for code and documentation. Open one directly, or open
an issue to suggest an idea or report a bug. See the [contributor guide](CONTRIBUTING.md).

<a id="автор-и-контакт"></a>
## Author and contact

**Richardas Kuchinskas** — Telegram [@hidanio](https://t.me/hidanio), [LinkedIn](https://linkedin.com/in/hidanio/).

Copyright © 2026 Richardas Kuchinskas.
