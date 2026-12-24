<a id="установка-одной-командой"></a>
# One-command installation

English | [Русский](SETUP.ru.md)

If Richi is installed, open `richi agents` in a terminal or go straight to
[checkpoint settings](#checkpoint-hooks). For a first installation, expand
your client’s row.

**Installers 1.5.1 and 1.5.2** accept the following command. Replace `claude` with `codex`, `cursor` or `antigravity` for another client.

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes
```

**From 1.6.0**, on a new installation, the commands below schedule checks every six hours
and install compatible stable releases automatically. For manual updates,
replace `--auto-update` with `--no-auto-update`. Omit `--yes` to review the
plan before confirming it in a terminal.

To check which agents and options the published installer supports, replace
`--agent ID --yes --auto-update` with `--help` in your client’s command.
On 1.5.1 and 1.5.2, you can enable automatic updates after installation with
`richi update auto enable --interval 6h --install`.

<details>
<summary>Install for Claude Code</summary>

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes --auto-update
```

</details>

<details>
<summary>Install for Cursor</summary>

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent cursor --yes --auto-update
```

</details>

<details>
<summary>Install for Antigravity</summary>

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent antigravity --yes --auto-update
```

</details>

<details>
<summary>Install for Codex</summary>

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent codex --yes --auto-update
```

</details>

See the notes for [Claude Code](#claude-code), [Cursor](#local-cursor-agent),
[Antigravity](#antigravity) and [Codex](#codex). If your client is missing
from the installer help, check the [source installation guide](INSTALLATION.md).
Custom clients can
[send events through the CLI](../skills/richi/references/CHECKPOINTS.md#other-clients).

You need macOS or Linux, curl and Python 3.9+ with sqlite3, venv and ensurepip.
On Debian/Ubuntu you may also need `python3-venv`. Git is required for repository history.

The installer puts a fixed release in `~/.local/share/richi/venv`, creates the
`~/.local/bin/richi` command and connects the Richi skill to the agent you chose.
Omitting `--agent` selects Codex.

If `install.sh --help` lists `--checkpoint-hooks`, new connections use
[checkpoint reminders](#checkpoint-hooks) in `remind` mode by default.
To skip checkpoint hooks, add `--checkpoint-hooks off` before `--yes` in the
command above. To allow a final review that may cost another model
call, use `--checkpoint-hooks once`. Read the permission instructions for the
selected client in `next_step`. In Codex, review and approve Richi’s commands
in `/hooks` or Settings → Hooks.

Open a new chat in the selected agent and choose its workspace. The agent can
initialize an empty store after selection. Open a new terminal for the PATH
change or use `~/.local/bin/richi` immediately. The installer can run before you have a workspace database. It leaves existing
workspace settings, chat bindings and data in place.

<a id="настройки-обновлений-при-установке"></a>
## Update settings at installation

The schedule applies to every workspace that uses this installation.
Check it with `richi update auto status`.

- On a first online installation of the latest release, confirming the
  interactive plan enables automatic updates every six hours unless you
  specify `--no-auto-update`.
- With `--yes`, the installer enables the schedule only if you also pass
  `--auto-update`.
- A new installation from a pinned version or local wheel leaves the schedule
  off. The installer rejects `--auto-update` with `--version` or `--wheel`.

Rerunning the installer preserves your update settings, including checks
only, disabled updates and a pause after rollback. If agent setup failed
after the installer marked the package as installed, a retry keeps those
settings even with `--auto-update`. If creation stopped before that point,
the retry starts a new installation. Repeat `--no-auto-update` to keep
updates off.

An online rerun can change the active release. It can also switch to a private
Python even if the Richi version stays the same. Automatic installation can then
pause at the next check. To resume, confirm the new environment with
`richi update auto enable --install`. This clears any blocked release and
sets the interval to six hours. To keep a custom interval, include it with
`--interval`. See [update settings](UPDATES.md#background-checks-and-installation-choice).

If you removed a previous environment but its schedule is still enabled or
its release metadata or setup journal remains, choose a new `--prefix`.
This prevents an old task from updating the replacement installation.

If the installer cannot confirm the schedule, Richi remains installed. The
installer prints a warning and reports `unconfirmed` in `auto_update.status`.
Check registration with `richi update auto status`. Once the scheduler is
available, run `richi update auto enable --interval 6h --install` to enable
automatic updates.

<a id="область-действия-и-существующие-настройки"></a>
## Scope and existing settings

Setup configures the selected client's local profile. Other profiles and
hosts need their own setup. Open chats may retain earlier instructions.
A successful connection verifies the installed files. Check permission to
run hooks in the client.

The instruction block authorizes scoped memory use and saving useful outcomes
during substantive work. Explicit read-only requests and workspace isolation
still apply. Project or user instructions can narrow the scope.

PATH setup supports zsh (`$ZDOTDIR/.zshrc` or `~/.zshrc`), bash (`~/.bashrc` plus
its first existing login profile, defaulting to `~/.bash_profile` on macOS or
`~/.profile` on Linux), and sh/dash (`~/.profile`).
Existing bytes are preserved. For another shell or an already managed PATH, use
`--no-path` and configure `~/.local/bin` yourself. Desktop agents can use the
stable absolute command included in the instruction block.

<a id="проверка-повторный-запуск-и-принятие-существующих-skills"></a>
## Inspect, repeat and adopt existing skills

Download the installer and check its agent list. Use your client’s ID to
preview the plan. This example uses Cursor.

```sh
curl -fL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh -o richi-install.sh
less richi-install.sh
sh richi-install.sh --help
sh richi-install.sh --agent cursor --dry-run --auto-update
```

The preview leaves the client unchanged. To install, repeat the last command
without `--dry-run` and confirm the plan in the terminal.

The bootstrap downloads a standalone installer over HTTPS and verifies its
SHA256 before execution. The installer verifies the official wheel's checksum,
size, identity and compatibility. Checksums detect corruption; authenticity
relies on the official GitHub repository and HTTPS. No PyPI package named Richi
is fetched. On macOS and glibc Linux (arm64 and x86-64), a new online
installation downloads a [private Python](UPDATES.md#private-python) and uses
its bundled pip. The system Python starts the installer. On other supported
systems the installer creates a virtual environment with that Python and upgrades
pip there. Offline installation with a local wheel keeps the original Python.

Repeating the installation reuses the managed environment, checks for a newer
stable release and reconciles setup without duplicate instruction blocks.
Interrupted first environments are retained as `.interrupted-*` backups before
retrying creation. Installer `--dry-run` shows the agent's parent
`skills_directory`. The selected release chooses the skill subdirectory,
which can depend on its rollback target. The installed command shows the exact
path and checks for integration conflicts.

For an existing installation, choose [your client’s setup command](#checkpoint-hooks).
Add `--dry-run` to preview it or `--yes` to apply a reviewed plan without prompting.

To let Richi manage an existing custom skill, add `--replace-skill` to the
installer or `richi setup` command for the selected client. Check the paths
in the plan first.

For Codex, existing directories/links are moved to `~/.agents/richi-skill-backups/`, outside
skill discovery. Symlink targets remain untouched. Legacy `${CODEX_HOME}/skills/project-memory`
copies are backed up under `${CODEX_HOME}/richi-skill-backups/`, avoiding duplicate skills. Unrelated command files,
symlinked instructions/parent directories and edited managed blocks cause an
actionable error without overwriting them. Edits outside managed blocks survive.

An environment without the installer's ownership marker is never overwritten.
Use its `richi setup` when supported. A permanent bootstrap predating setup needs
a new empty `--prefix`; keep the old environment and reconcile its command symlink
before connecting the replacement. Workspace data is independent of environments.
Never use `pip install -U` on a managed installation with staged releases.

<a id="обновления-откат-и-разработка"></a>
## Updates, rollback and development

```sh
richi update check
richi update apply
```

To return to the previous release later, use `richi update rollback`.

Fresh installations of Richi 1.2.1 and later register the skill as `richi`. An update delivers the
renamed skill to all connected agents. While the rollback release still expects
`project-memory`, the managed directory and instruction block keep their old
names. Codex already lists the skill as Richi in new chats. When both releases
support the rename, the updater moves the managed link and updates the block.
If a development checkout still supplies only `project-memory`, its agents
keep using that checkout and its original skill name.

If an older updater encounters your own `richi` skill, the next
`richi chat current` lists the conflicting paths in `skill_conflicts`.
This includes a skill in another folder that declares `name: richi` and
skills that Cursor discovers under other agents' profiles. The `managed_skill`
field identifies Richi's verified copy. Rename the personal skill or move it
outside discovery. For paths managed by setup, the notice also offers a
read-only preview of the backup.

For nested skill directories, Richi checks up to 100,000 entries per root.
If it reaches this limit, setup and renaming stop before changing the profile.
During the transition, `chat current` lists the partially scanned directories in
`skill_conflicts[].incomplete_roots`. Move unrelated files outside those roots and retry.

During that transition, clients that derive a slash command from the directory
may still use the old name. Cursor expects the directory to match the skill name,
so `/richi` may only appear after the directory moves. Until then, the Cursor
session hook gives the agent the path to the installed `SKILL.md`.
[Cursor skill format](https://cursor.com/docs/skills#frontmatter-fields).

The complete skill and references are bundled from `skills/richi/` into
the wheel. Update and rollback switch its managed link to the matching package.
A journal ties skill links, ownership records and Python paths to the active
release. An ordinary CLI call such as `richi config show` finishes or undoes
an interrupted switch. Help, `richi --version`, `richi setup --status`,
`richi setup --dry-run` and `richi agents --status` leave the journal alone.
The updater recovers files under the installation lock during apply, rollback,
cleanup or authorized automatic installation and recovery. Checks, status and
disabling the scheduler leave these files alone. Richi preserves edited files
and replaced links and stops the switch if they conflict.
Releases without the setup protocol cannot replace a managed integration. Open
a new chat after updating, since running agents may retain loaded skill content.

Workspace dev settings are preserved. For every connected agent,
`richi config set dev true` links the skill to the checkout's `skills/richi`
or to `skills/project-memory` when the rollback release or a pinned checkout
requires the old name. `richi config set dev false` restores the release skill.
When the directory name changes, the launcher updates the skill name in the managed
instructions in the same recoverable transaction. `agent_skills` reports the result.
The installed release supplies the launcher, hooks and PATH blocks. Links are user-wide and follow
the latest `config set dev` in any registered workspace; ad hoc `--config` or
`RICHI_CONFIG` files do not move them. Updates and rollbacks keep checkout
links; before rolling back to 1.1.0 or older, run `richi config set dev false`.
Details: [what dev switches](INSTALLATION.md#what-dev-switches).

Check the selected agent’s `skill_mode` (`release` or `dev`) and expected
`skill_link` with its [status command](#checkpoint-hooks). If the development
checkout loses its skill, Richi reports `repair_required` and `dev_skill_error`.
Run setup again for that agent to restore its release skill. An agent
connected later follows the links of the agents already connected. An existing link that already
points to exactly the managed target is adopted without `--replace-skill`; other
existing skills still require it. Setup never edits the source checkout.

<a id="офлайн-установка"></a>
## Offline installation

Download `richi-installer.pyz`, its checksum, `richi-release.json` and the wheel
from the same trusted release. Verify the archive checksum. This example connects
Codex. For another agent, add the option listed by `python3 -I richi-installer.pyz --help`.

```sh
python3 -I richi-installer.pyz --yes --wheel richi-X.Y.Z-py3-none-any.whl --manifest richi-release.json
```

Offline mode uses ensurepip and keeps its bundled pip version. Repeating
the installation with the same initial wheel reuses the environment. For
a different wheel, choose a new `--prefix` or update online with
`richi update apply --version X.Y.Z`. The `--version` option pins the wheel
version. The bootstrap script always downloads the latest stable installer.

Before publishing, CI tests the exact wheel and installer on Python 3.9, 3.12,
3.14 and 3.15 on Linux and Python 3.9 and 3.15 on macOS.
See the [release guide](RELEASING.md).

<a id="резервные-копии-восстановление-и-удаление"></a>
## Backups, recovery and removal

The [status command](#checkpoint-hooks) for each agent reports managed paths and pending recovery without making changes.
Setup output gives the private `setup-backups` directory. Its JSON files retain
original bytes (base64), modes, links and adoption backup paths. They can contain
private instructions: do not publish them. Keep a pending `setup-pending.json`
and installation generations intact for recovery. If files changed after a
crash, back up both versions and reconcile the reported path before retrying;
automatic recovery refuses to overwrite those edits.

To remove this Richi installation manually, first disable automatic updates,
[turn off checkpoint hooks](#checkpoint-hooks) and [disable managed MCP entries](#mcp-server)
for each agent that uses them. For Antigravity, remove the dedicated rule file
`~/.gemini/config/rules/richi.md` (or legacy `richi-project-memory.md` on
unmigrated 1.2–1.4 profiles). For Cursor, remove the Richi `sessionStart`
entry from `~/.cursor/hooks.json` and the dedicated
`~/.cursor/richi/session_start.py` and `~/.cursor/rules/richi.mdc` (or legacy
`richi-project-memory.mdc`) files. For Codex or Claude Code, remove only the `richi:project-memory` block
from the reported global instruction file. For Claude Code also remove the Richi
`SessionStart` entry from its `settings.json` and the managed session script.
Remove the `richi:path` blocks from the reported shell profiles. Verify targets before removing
the managed skill and command symlinks; optionally restore the reported skill
backup. Then remove the dedicated environment and its installation metadata if
unused. Keep workspace data. This release has no automatic uninstaller; removing
the integration never requires deleting the whole AGENTS.md file.

## Connecting Codex, Claude Code, Cursor and Antigravity

If Richi is already installed, start with `richi agents --status` in a terminal.
This read-only command lists the clients this package supports, whether it
detected each client and which checkpoint mode each connection uses. Run
`richi agents` to open the interactive menu. Select a connected agent to
change its mode or turn off checkpoint hooks. New connections default to
`remind`. To select another mode from the start, use
[setup with an explicit mode](#checkpoint-hooks).

On Richi 1.0.1, use `richi setup --yes` to connect Codex and `richi setup --status`
to inspect it. That launcher predates the agents menu and the `--agent` option.
Claude Code requires Richi 1.1.0 or later, local Cursor Agent requires 1.2.0 or
later, and Antigravity requires 1.2.2 or later. Once a stable release supports your client, run `richi update apply`
on the older installation. Check that the client appears in `richi setup --help`
before connecting it. The installed launcher supplies the agent choices even
in dev mode.

### Codex

For Codex, setup links `~/.agents/skills/richi` and covers local chats
in the selected profile, including projectless chats. It uses `${CODEX_HOME:-$HOME/.codex}/AGENTS.md`, unless a nonempty
`AGENTS.override.md` takes precedence. Setup preserves `config.toml`,
approval settings and disabled skills. It refuses instructions exceeding
Codex's default 32 KiB discovery budget. Check Codex settings if you lowered
the limit or disabled any skills.
See official [skills](https://learn.chatgpt.com/docs/build-skills) and
[instruction discovery](https://learn.chatgpt.com/docs/agent-configuration/agents-md).

Codex can disable an individual skill by its `SKILL.md` path in
`[[skills.config]]` in `$CODEX_HOME/config.toml`. If you are upgrading from
v1.2.0 or earlier and disabled the skill by its resolved package path, first
add `enabled = false` for the absolute path to
`~/.agents/skills/project-memory/SKILL.md`, using your home directory in place
of `~`. The old updater changes the package target on the first upgrade.
Once the installed launcher supports the rename, if setup, an update or a dev
switch would enable a previously disabled skill, it stops before changing
the links. To keep it disabled, retain the existing entry and add an entry
with `enabled = false` for the exact destination `SKILL.md` printed in the
message, then retry. Keeping both paths also protects rollback. On Python
3.9–3.10 Richi uses pip's TOML reader when available. Without a reader a
possible disabled-skill setting defers the change until the configuration
can be checked with a TOML-capable installation.

### Antigravity

On macOS, Richi also finds Antigravity in `/Applications` and `~/Applications`
before its first launch and without a shell command on PATH.

```sh
richi setup --agent antigravity --dry-run
richi setup --agent antigravity --yes
richi setup --agent antigravity --status
```

Setup links `~/.gemini/config/skills/richi` and installs the dedicated global
rule `~/.gemini/config/rules/richi.md` (`trigger: always_on`), migrating an
unedited legacy `richi-project-memory.md` rule from Richi 1.2–1.4 automatically
and leaving `~/.gemini/config/AGENTS.md` and `GEMINI.md` untouched. Existing custom
skills are backed up under `~/.gemini/config/richi-skill-backups/` when
`--replace-skill` is supplied.

Open a new Antigravity chat. Antigravity passes `ANTIGRAVITY_CONVERSATION_ID`
and `ANTIGRAVITY_AGENT=1` to command shells, and Richi identifies the chat as
`antigravity:<id>`. If the variable with the ID is missing, pass the actual
conversation ID with `--chat antigravity:<id>`. Choose a workspace once per chat.
Delegated subagents receive their own IDs, so the parent agent passes
`--chat antigravity:<id>` when delegating Richi work (memory, artifacts, tasks
or scenarios). If Antigravity's
terminal sandbox restricts files outside the workspace, such as Richi's user
directories or a linked worktree's main `.git` directory, allow access in
Antigravity settings or approve running `richi` outside the sandbox.

### Local Cursor Agent

On macOS, Richi also finds Cursor in `/Applications` and `~/Applications`
before its first launch and without a shell command on PATH.

```sh
richi setup --agent cursor --dry-run
richi setup --agent cursor --yes
richi setup --agent cursor --status
```

Setup links `~/.cursor/skills/richi`, installs the user rule
`~/.cursor/rules/richi.mdc` (migrating an unedited legacy
`richi-project-memory.mdc` rule from Richi 1.2.2–1.4 immediately, or on the
next update from 1.2.0–1.2.1) and adds a
`sessionStart` hook to `~/.cursor/hooks.json` alongside your existing hooks. The hook runs
`~/.cursor/richi/session_start.py`. [Cursor skills](https://cursor.com/docs/skills)
and [user rules](https://cursor.com/help/customization/rules).

Open a new local Cursor Agent chat. The hook gives the agent the exact
`--chat cursor:<id>` argument for every Richi command, including the first
`chat current`. Choose a workspace once per conversation. Richi reuses that
binding whenever Cursor supplies the same chat ID. If the agent has no
hook-provided ID, it waits for one before calling Richi. Check the Hooks output
channel in Cursor and open a new chat after fixing the hook.
When an active scenario run belongs to the chat, the session hook also notes
it; optional `Stop` and `PreCompact` hooks are documented in
[SCENARIOS.md](SCENARIOS.md).
[Cursor hooks](https://cursor.com/docs/hooks#sessionstart).

### Claude Code

```sh
richi setup --agent claude --dry-run
richi setup --agent claude --yes
richi setup --agent claude --status
```

Claude setup installs the bundled skill under
`~/.claude/skills/richi`, a managed block in `~/.claude/CLAUDE.md`, and a
SessionStart hook in `settings.json`, preserving unrelated settings and hooks.
`CLAUDE_CONFIG_DIR` selects an alternate profile. Existing copied skills require
`--replace-skill`, which backs them up outside skill discovery.

Start a new local Claude Code session. The hook uses the actual session ID as
`RICHI_CHAT_ID=claude:<session_id>` and provides an explicit `--chat` fallback in
session context. Resumed sessions retain identity; new sessions choose a workspace
independently. Setup does not override disabled hooks or permission policies.
Active scenario reminders arrive through the same session hook; optional `Stop`
and `PreCompact` hooks are documented in [SCENARIOS.md](SCENARIOS.md).
[Claude profile layout](https://code.claude.com/docs/en/claude-directory)
and [SessionStart hooks](https://code.claude.com/docs/en/hooks#sessionstart).

### Package compatibility

Managed skills and session scripts follow package updates and rollbacks together.
Richi checks that each configured agent has a compatible adapter in the selected
release before activation. This applies to Cursor and Antigravity when rolling back to a package
that predates their adapters. Launcher changes require installing a new package,
even with dev mode on.

<a id="checkpoint-hooks"></a>
## Checkpoint reminders in ordinary chats

Richi installs checkpoint hooks for **Claude Code, Cursor, Antigravity and Codex**.
Check that `richi setup --help` lists `--checkpoint-hooks`. Even in dev mode,
the installed launcher supplies this option. For a custom client, register
its skill sources and [connect its chat events](../skills/richi/references/CHECKPOINTS.md#other-clients) separately.

[Compare modes and see how a second agent can use a saved decision](CHECKPOINT_HOOKS.md).

New connections default to `remind`. Repeating setup without `--checkpoint-hooks`
preserves the current mode, including `off`. Agents connected before this feature
stay on `off` until you enable hooks for them.

| Mode | What happens |
| --- | --- |
| `remind` | Richi can prompt the agent to check a result during the turn. It never requests another turn. |
| `once` | If a result still needs review at a normal stop, Richi can request one extra review. This can cost another model call. |
| `off` | Setup skips checkpoint hooks on first connection or removes the managed checkpoint hooks for this agent. Other hooks stay in place. |

### Change the mode in the map

For a connected agent, open the map with `richi map`. Go to **Settings → Checkpoint hooks**
(**Настройки → Хуки чекпоинтов**). Expand the agent’s row. Select **Хуки выключены**
(`off`), **Только подсказка агенту** (`remind`) or **Подсказка и проверка в конце**
(`once`) and save. If you collapse a row before saving, it shows the current
mode and an unsaved change indicator.
The choice applies across your workspaces. A read-only tab shows the saved
modes. Reopen the map from the terminal to edit. If another tab or the CLI
changed a mode, the map asks you to review the latest choice before saving.
Changing a mode leaves the agent's other settings intact.

### Choose or change a mode in the terminal

Run `richi agents --status` to see all connections. Open the section for your
agent and run **one** command. The mode commands work on first connection and
later. Review the proposed changes before confirming with `y`. For a preview
only, append `--dry-run` to a mode command. In scripts, `--yes` applies
the changes without asking. Omitting `--agent` selects Codex.

<details>
<summary>Claude Code</summary>

- Check mode — `richi setup --agent claude --status`
- Hints only — `richi setup --agent claude --checkpoint-hooks remind`
- Allow final review — `richi setup --agent claude --checkpoint-hooks once`
- Disable checkpoint hooks — `richi setup --agent claude --checkpoint-hooks off`
- Refresh and keep mode — `richi setup --agent claude`

</details>

<details>
<summary>Cursor</summary>

- Check mode — `richi setup --agent cursor --status`
- Hints only — `richi setup --agent cursor --checkpoint-hooks remind`
- Allow final review — `richi setup --agent cursor --checkpoint-hooks once`
- Disable checkpoint hooks — `richi setup --agent cursor --checkpoint-hooks off`
- Refresh and keep mode — `richi setup --agent cursor`

</details>

<details>
<summary>Antigravity</summary>

- Check mode — `richi setup --agent antigravity --status`
- Hints only — `richi setup --agent antigravity --checkpoint-hooks remind`
- Allow final review — `richi setup --agent antigravity --checkpoint-hooks once`
- Disable checkpoint hooks — `richi setup --agent antigravity --checkpoint-hooks off`
- Refresh and keep mode — `richi setup --agent antigravity`

</details>

<details>
<summary>Codex</summary>

- Check mode — `richi setup --agent codex --status`
- Hints only — `richi setup --agent codex --checkpoint-hooks remind`
- Allow final review — `richi setup --agent codex --checkpoint-hooks once`
- Disable checkpoint hooks — `richi setup --agent codex --checkpoint-hooks off`
- Refresh and keep mode — `richi setup --agent codex`

</details>

You can also select a connected agent in `richi agents`. At the prompt,
type `remind`, `once` or `off`, review the revised plan and confirm with `y`.

### Verify the connection

1. Check `status` and `checkpoint_hooks` in the output of the status command.
   A configured mode describes the files Richi installed. The client controls
   permission to run them.
2. When you enable or change active hooks, setup displays a permission notice
   in the terminal and includes it in `next_step`. The map shows a reminder
   above the agent list. In Codex, review Richi’s
   `checkpoint_bridge.py` commands in `/hooks` or Settings → Hooks and approve
   them. In the other clients, review and allow those commands if prompted.
3. Open a new chat in the registered project and choose its workspace.
   [Check when your client can deliver a hint](CHECKPOINT_HOOKS.md#clients).

With `off`, project rules may still include a hint for an active assignment.
Set `RICHI_CHECKPOINT_HOOKS=off` in the client’s environment to silence both
the hooks and that hint.

### Refresh or remove hooks

Check the paths in the preview. With hooks enabled, setup installs a small
Python script in the agent profile and updates Claude's `settings.json` or
the other clients' `hooks.json`. Backups use the usual setup directory.
An edited registration or script stops the change. Review those edits
before retrying. If Codex and Claude share a profile directory, each keeps
its own script. Codex, Cursor and Antigravity use different formats for
`hooks.json`. Use separate files or enable checkpoint hooks for just one
agent per file.

After a launcher update, refresh each affected connection using the command
for your agent above and check permissions again. Before uninstalling Richi or
rolling back to a launcher without this option, disable checkpoint hooks for
each connected agent.

Check the event support in your version of [Codex](https://learn.chatgpt.com/docs/hooks), [Claude Code](https://code.claude.com/docs/en/hooks),
[Cursor](https://cursor.com/docs/agent/hooks) or [Antigravity](https://antigravity.google/docs/hooks/).
See [checkpoint events and limits](../skills/richi/references/CHECKPOINTS.md#ordinary-chat-events)
for custom clients, privacy and handling missed events.

<a id="mcp-server"></a>
## MCP server (`richi mcp`)

`richi mcp` serves Richi's session, guide and workspace commands over standard
input and output using the Model Context Protocol (`2026-07-28` per-request
metadata and earlier `initialize` revisions `2024-11-05` through `2025-11-25`).

- **MCP-only hosts without shell access** need `richi mcp` to read and write
  Richi workspaces.
- **CLI-capable agents** (Codex, Claude Code, Cursor, Antigravity) default to
  `--mcp off` so chats that already run the `richi` CLI through the skill pay
  no per-turn MCP tool schema tokens. Enable `--mcp core` or `--mcp all` when
  you want typed MCP tool calls or run chats with terminal tools disabled.

| Profile / mode | Behaviour |
| --- | --- |
| `core` | Exposes 20 compact tools (session binding, `read_guide`, `init`, `project_check`, 11 everyday commands, plus `describe_command`, `run_read_command` and `run_write_command` reaching every remaining command). |
| `all` | Exposes one direct MCP tool per cataloged command (`richi mcp --tools all`). Use only in clients that filter or lazy-load large tool catalogs. |
| `off` | Default for new connections. Skips MCP registration or removes Richi's managed `richi` entry while preserving other MCP servers and comments. |

### Register or remove via `richi setup`

Preview or apply user-scoped MCP registration for any supported client
(omitting `--mcp` on later runs keeps the current mode):

```sh
richi setup --agent codex --mcp core --dry-run
richi setup --agent codex --mcp core --yes
richi setup --agent claude --mcp core --yes
richi setup --agent cursor --mcp all --yes
richi setup --agent antigravity --mcp core --yes
richi setup --agent cursor --mcp off --yes
```

Setup updates the client's user MCP configuration in the same recoverable
file journal as skills and hooks:

- **Codex:** `${CODEX_HOME:-$HOME/.codex}/config.toml` (`# richi:mcp:start` … `# richi:mcp:end` block for `[mcp_servers.richi]`)
- **Claude Code:** `~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json` when `CLAUDE_CONFIG_DIR` is set (`mcpServers.richi`)
- **Cursor:** `~/.cursor/mcp.json` (`mcpServers.richi`)
- **Antigravity:** `~/.gemini/config/mcp_config.json` (`mcpServers.richi`)

If a manual `richi` server already exists without a setup receipt, `richi setup --status`
reports `"mcp": "unmanaged"` and `--mcp` refuses to overwrite or delete it. Before
uninstalling Richi or rolling back to a release without `richi mcp` (`v1.5.2` or
earlier), disable managed MCP registrations for each connected agent with
`richi setup --agent <agent> --mcp off --yes`.

### Manual configuration for other MCP clients

Point any stdio MCP client at the installed `richi` binary without global
workspace, `--chat` or `--project-path` flags:

```sh
richi mcp
richi mcp --tools all
```

```json
{
  "mcpServers": {
    "richi": {
      "command": "/Users/you/.local/bin/richi",
      "args": ["mcp"]
    }
  }
}
```

The server opens no database itself. In a new conversation the agent calls
`chat_open` (when it has no conversation ID of its own), checks `chat_status`,
asks once which workspace to bind with `chat_bind`, loads standing rules via
`with_rules` or `rules_show`, and passes `chat` (plus `project_path` for
repository work) on each tool call. After `richi update apply` (or `rollback`
between releases that include `richi mcp`), an idle server started from a
managed installation re-executes automatically on the active release without
dropping the client stream; if the installation rolls back to an earlier release
without `richi mcp`, a running server keeps serving its open connection.

## Adding another agent to Richi

The menu lists built-in integrations from the installed package.
To add a client to this menu, ship an adapter in the package.
For a custom integration outside the menu, use `richi skill-sources` and
the [chat event interface](../skills/richi/references/CHECKPOINTS.md#other-clients).

Register the agent in `src/richi/agents.py` and its setup adapter in
`launcher/richi_launcher/agent_adapters.py`. Keep the shell variables and
chat ID prefixes in sync with `chats.py`. To support checkpoint hooks,
list the client's events in `checkpoint_setup.EVENTS` and handle its chat
identity, events and native responses in `checkpoint_bridge.py`.

The setup adapter follows the same interface as `claude_setup.py`.

- `LABEL` and `INSTRUCTION_LIMIT` describe the client and its instruction budget
  (`None` if no smaller limit is known).
- `detected()` checks the client's executable/profile without writes.
- `paths(current=None)` returns the profile, effective instruction file and
  skill path. Validate overrides and an existing record's profile here.
- An optional `instruction_file(block)` returns the complete file as bytes when
  an adapter owns a dedicated instruction file. Cursor and Antigravity use this
  to add frontmatter to their user rules. Richi checks the complete file for local edits.
- `setup_operations(ctx, profile, current, replace_skill)` and
  `activation_operations(ctx, record, site)` return `(extra_metadata, operations)`.
  Plan changes with `setup_files`; never write directly. The activation method
  reads the selected package's resources, including during rollback, and uses
  stored paths rather than the current shell's profile override.

Shared code owns locks, skill links, instruction/PATH blocks, backups, manifests
and recovery. Dev mode is shared as well: `config set dev` and activation move the
skill path returned by `paths()` for every configured adapter, so an adapter needs
no dev-specific code; its own files keep following the installed release. Adapter metadata must not overwrite shared fields. The catalog's
version describes the adapter's persisted metadata/resource contract, not the
Richi release. Compatible releases retain it; incompatible versions fail closed
until an explicit migration exists. Release inspection reads literal data without
executing candidate code. Preserve literal `AGENTS`, `DEV_SKILL_PROTOCOL` and
the session adapters' `HOOK` assignments.

Each adapter must provide a stable chat identity and preserve the user's explicit
workspace choice. Test its profile/settings behavior in a synthetic home;
`tests/test_agent_adapters.py` verifies the shared flow with a third test adapter.
