<a id="обновления-из-github-releases"></a>
# Updates from GitHub Releases

English | [Русский](UPDATES.ru.md)

Richi is installed in a dedicated Python environment. After the initial
installation, obtain published stable versions with:

```sh
richi update check
richi update apply
```

To return to the previous release later, run `richi update rollback`.

For the first upgrade from a version without preference review, run
`richi update apply`, then `richi rules review-preferences` in the new version.
On subsequent upgrades, `richi update apply --review-preferences` shows the first
page of historical preferences immediately after activation. At a terminal,
plain `update apply` also offers this review. The review uses the current CLI
workspace or the chat's binding. Use the returned `next_after` with
`rules review-preferences --after` for the next page.
The next load of standing rules also shows pending preferences for that scope.
Use `rules review-preferences --entry ENTRY_ID` to compare one preference with
the rules that already apply. Confirm which rules cover it and what, if anything,
should change. [Reviewing preferences](../skills/richi/references/RULES.md#preferences-saved-as-entries)

`check` only queries the official `Hidanio/Richi` repository and shows the current
and previous installed versions. `apply` downloads the latest stable release.
To select a specific release, use `--version X.Y.Z` with `check` or `apply`.
Drafts and prereleases are not installed. When no releases exist, the result is
`no_release`; code being present on the main branch does not mean a release exists.
Network failures do not change the installed code.

Updates affect the **entire installation**, across every workspace using it.
Update commands do not accept `-w`, `--config`, `--db` or `--project-path`.
Installing a release runs independently of workspace selection and database reads.
The optional preference review reads the selected store after installation succeeds. Existing
chat bindings, `dev` settings, source paths, SQLite and captured Git bytes remain
unchanged. With dev enabled, memory commands keep using source code and managed
skill links stay on the checkout; `dev false` selects the installed release and
its skill. Broken dev sources do not block release checks or installation.
Releases up to 1.1.0 cannot maintain checkout skill links: run
`richi config set dev false` before rolling back to one of them
([what dev switches](INSTALLATION.md#what-dev-switches)).

Before a rollback, check the connected agents with `richi agents --status`.
If Cursor or Antigravity is configured, Richi refuses a release that lacks a
compatible adapter for that agent even with `dev false`. The current release stays active.

<a id="private-python"></a>
## Private Python

The official online installer uses CPython 3.15.3 from
[Astral's standalone builds](https://github.com/astral-sh/python-build-standalone/releases/tag/20261211)
on macOS and glibc Linux for arm64 and x86-64. The launcher pins the asset,
size, SHA-256 and unpacked contents for each target. The interpreter lives in
the installation's own `runtimes` directory. Richi leaves the system Python,
your shell configuration and other virtual environments alone.

Existing installations first accept a compatible wheel on their original Python.
On the next `update apply` or scheduled installation, Richi prepares both the
requested release and the rollback release on the private interpreter. This
can run even when the application version is unchanged. Check-only policies
never install it. A scheduled check without installation reports `up_to_date`
when the wheel matches and only the Python switch is pending. Run
`richi update check` to see that switch.
Richi switches only dedicated environments created by its
installer on supported systems. It skips the switch if it detects extra
packages or commands, modified Richi files or unexpected interpreter links.
It cannot detect every use of a shared environment. For example, it does
not inspect edits inside pip, shell activation scripts or external scripts
that use the same Python. If an old process is
still using the original environment, the switch can return `busy` and retry
on the next installation attempt.

Keep the original Python available until `update check` reports a path in
`installation.managed_python` and no `installation.previous.python_error`.
That error means the rollback environment no longer uses the recorded Python.
A newer release can replace a damaged rollback environment while the current
release is healthy. The new bootstrap checks the selected release before
starting it. A retained older bootstrap or rollback manager keeps its own
checks until replaced. The console, agent hooks and scheduler keep
their existing paths. Offline rollback follows the [schema rules](#schema-support)
and agent compatibility checks below. Both releases use the same Python, so rollback cannot repair
damage to the interpreter itself. A failed transfer leaves the prior pair
selected. A later update or cleanup reconciles interrupted file changes.
The scheduler can finish confirming a switch only for the exact generation
recorded before activation.

<a id="установка-и-откат"></a>
## Installation and rollback

The updater checks the version, launcher protocol, supported schemas, wheel size
and SHA256, then creates a separate environment for the candidate. Installation
uses only the verified wheel, without downloading dependencies from PyPI. A
separate process checks candidate imports and version before activation.
Updaters after 1.1.0 then compile the candidate's modules to bytecode once, so
commands do not recompile them at every start; a release that fails to compile
is refused. Versions installed by updates run without writing bytecode. After
successful checks, the current-version pointer changes atomically. A failed
candidate is removed; the current version stays in place.

`rollback` switches to the previous version without network access. It swaps the
two versions, so another rollback restores the version that was current before
the first rollback. `apply` cannot downgrade; use explicit rollback for that.
An installation from a checkout has no verified published-wheel identity, so a
release with the same version number can be installed once. A matching version
number alone does not prove identical builds.

`check` returns `incompatible_release` and `can_apply: false` if a release is
incompatible with the current Python, updater protocol or protocol-1 manifest
fields. If the wheel for an already verified installed release is replaced by
another file with the same version number, the result is `release_changed` and
installation is rejected. A corrected build needs a new version. Background checks
without automatic installation report these reasons as well and do not suggest an
installation command for a blocked release. The database schemas a release
supports are known only from its self-check, after download: a release that would
drop a supported schema is refused at installation and its staged copy removed.

Updating does not migrate a database. Every protocol-1 release keeps the manifest
fields that updaters up to 1.0.1 accept: `database_schemas` is always `[1, 2]`, and
`map_schema` and the release's `memory.VERSION` are always 2. The schemas a release
actually supports come from its own self-check (`memory.SUPPORTED_VERSIONS`) and
are recorded for each installed generation. Any managed installation, including
one on 1.0.1, therefore reaches the latest protocol-1 release with one
`richi update apply` (or automatic installation), however many releases it
skipped. Maintainers: see the [release contract](RELEASING.md#protocol-1-release-contract).

Richi 1.5.2 supports database schemas 1 through 8. New stores use schema 8.
Project to-dos and the backlog require schema 4 or later. The board requires schema 5 or later. Artifact reads, exports and full backups support schema 6 or later. Artifact writes (`put`, `link`, `tag`, `unlink`, `reinstate`, `shorten`, `repack`) and task-use history (`artifact show --section task-history`) require schema 7 or later, and scenario runs require schema 8. Run `richi migrate` explicitly to upgrade an existing store before using them. On schema 6, `entity put` still supports edits to an existing artifact card’s title and tags with `expected_updated_at`. See
[graph migration](../skills/richi/references/GRAPH.md).

After saving your first [task checkpoint](../skills/richi/references/CHECKPOINTS.md),
use Richi 1.5.2 or later for backups and integrity checks. Earlier versions can
omit Git snapshots referenced only by checkpoints or flag a rebuilt search index
as invalid. Make a full backup before rolling back.

<a id="forward-only"></a>
### Stores upgrade forward only

Richi promises one direction. Every published release updates to the latest one,
every release reads the stores of all earlier schemas, and `richi migrate`
upgrades such a store to the current schema. Nothing is promised the other way:
an older release may not read a store that a newer one upgraded, and neither a
package rollback nor a runtime switch downgrades a store.

For a registered artifact store, take a full `artifact backup` before migrating. Save the private configuration and registration with it. To return to an earlier artifact schema, use the matching runtime to restore that bundle into an empty registered destination. During a fresh restore of a schema 6 or 7 bundle the schema-8 runtime upgrades its staged copy to schema 8. [Artifact recovery](../skills/richi/references/ARTIFACTS.md#recovery)

Before changing the schema, `migrate` writes a verified SQLite snapshot to `backups/` beside the database, named
after the schema the copy has (`memory-schema2-<time>.sqlite3`), and reports the
path as `backup`. If the copy cannot be written or fails its integrity check,
migration does not start. If migration fails later, its transaction is rolled
back, the store is unchanged, and the error names the copy. Copies are never
deleted automatically; `richi storage stats --files` shows what they occupy.

The current release still reads the copy, so the data can go back without
changing the installed version. Stop the map and every Richi command that uses
the workspace, and move the database together with any `-wal`, `-shm` and `-journal` files
aside. In a terminal, use the `config_file` and `database` paths from
`richi config show` for the intended workspace. If the default workspace has
no config file, replace `--config '/path/to/config.json'` below with `-w default`.

```sh
richi --config '/path/to/config.json' --db '/path/to/backups/memory-schema2-20261115T101500000000Z.sqlite3' backup --output '/path/to/memory.sqlite3'
richi --config '/path/to/config.json' --db '/path/to/memory.sqlite3' check
```

For a registered artifact workspace, the SQLite-only command above can recover the catalog at its original path when its registration and all referenced files are still present. Restore the registration first. Writing to the vacant registered database path starts a new artifact generation. Read the task-use history again before issuing a correction. A copy made at an ordinary backup path preserves the original generation. Use `artifact restore` with a full bundle to recover missing files.

`backup` verifies what it wrote and refuses a path that still has a database or
any of its SQLite sidecars. The original database may need them for recovery. Records
written after the migration are not in the copy. Migration does not touch the
captured Git bytes in `artifacts/git/`, and the copy does not contain them.

<a id="pending-legacy-copy"></a>
#### Recovering an interrupted first migration from a replacement file

Read the [owner’s offline recovery procedure](../skills/richi/references/ARTIFACTS.md#pending-legacy-copy).

<a id="schema-support"></a>
The manager records verified database-schema support per installed generation.
Activation and rollback refuse to remove supported schemas, including a rollback
from support for 1/2/3 to 1/2. This conservative check does not open workspace
databases and applies even when no database has been migrated. A bootstrap
installed by 1.1.0 or later also checks before handing rollback to the previous
manager, using recorded metadata even if the current package is damaged.
The original 1.0.x bootstrap lacks this check. A switch from another Python
minor version to 3.15 installs a new bootstrap with the check. Installations
already on 3.15 keep their original bootstrap.
Rollback between generations with compatible schema support remains available. A
refusal reports that package rollback does not roll back databases; select a
compatible release.

Updaters up to 1.0.1 perform their own rollback without this check. If a store is
at schema 3 (migrated, or created by a release whose `init` used schema 3) and you roll back to
1.0.1, it refuses to open that store and changes nothing in it; run
`richi update apply` to return to the latest release. Once Claude Code is
connected, 1.0.1 refuses the rollback itself, because it cannot maintain that
integration. If automatic installation was enabled, that refused rollback leaves it
paused; resume it with `richi update auto enable --install`. Later releases restore
the previous pause state when a rollback fails. After a rollback to 1.0.1 from a setup
that 1.1.0 wrote last, `richi setup --status` may report Codex as `repair_required`
although it works; `richi setup --yes` rewrites the record. Releases after 1.1.0
write records that 1.0.1 accepts.

<a id="updater-protocols"></a>
## Updater protocols

Every release so far uses updater protocol 1. A release that needs a newer
protocol is reported as `incompatible_release` (or rejected when its manifest is
read) and nothing is installed or changed; its release notes describe how to move
to it. Maintainers keep protocol-1 installations updatable as described in the
[release contract](RELEASING.md#protocol-1-release-contract).

<a id="сколько-версий-хранится"></a>
## Version retention

The current version and one previous version are retained. A candidate exists
temporarily during installation. Every running command, map and child process
holds a lease on its version; cleanup does not delete code still in use. A
retired but leased version may temporarily increase the number of directories.
After those processes finish, cleanup runs on the next update, rollback or
explicit invocation:

```sh
richi update cleanup
```

The result lists removed and deferred versions and cleanup errors. `check`
does not delete anything. The original environment retains Python and a small
bootstrap module. When this version switches Python or removes the original
package, it leaves a module that lets checkpoint hooks from Richi 1.5.2 read
chat bindings through the active release. The trusted profile script stays
unchanged. If an older manager already removed that package, reminders can
stop until a successful Python switch. Cleanup cannot restore the module
once the old manager has dropped the original installation record.
Richi removes retired seed code only when the installed wheel's `RECORD`
identifies the remaining files. If that proof is missing or
a local edit is present, cleanup reports the problem and keeps the files.

State lives under `installations/` in Richi's platform data directory, separately
for each original Python environment. `update check` shows the paths. Workspace
settings do not determine installed code locations. Do not manually move managed
environments or edit version pointers.

<a id="работающая-карта-и-первоначальный-переход"></a>
## Running maps and the initial transition

New CLI invocations use the new version immediately. A running map follows the
installation as well; no manual step is needed after `update apply`, automatic
installation or `update rollback`. Refresh an open browser tab: the URL does not
change.

- A map started by this release or later re-executes itself on the newly current
  version, keeping its process and URL; a foreground `richi map serve` stays in
  its terminal. If that version is this release or later too, it takes over the
  map's listening socket, so connections made during the switch wait for it
  instead of failing; a switch to 1.1.0 or earlier closes the port for a moment.
  Right after activation the updater asks the maps it finds to do
  so: those registered by a managed installation and those on the default ports
  (8765 and the next ten, or from `RICHI_PORT`). It waits for them and reports
  them in its JSON result as `maps`, one entry per map with `url`, `pid` and
  `status`:
  - `restarted`, with `from_version` and `version`: the map now runs the
    activated version;
  - `current`, with `version`: it already did, for example because it followed
    by itself;
  - `restart_required`, with `from_version` and `error`: an older map, see below;
  - `pending` or `failed`, with `from_version` and `error`: the map was asked
    and has not switched, for example because it keeps its version (next item).

  Activation results also carry `restart_maps_required`, which is `true` while a
  found map still runs an older version. If looking for maps fails, the update
  stays committed; `maps` is then empty, `maps_error` explains why and
  `restart_maps_required` is `true`. Other update commands (`check`, `status`,
  `cleanup`) do not report maps. If an older manager changes the current
  version, for example a rollback performed by 1.1.0 or earlier, the map
  notices it and follows by itself about five seconds later.
- Before it follows, a map starts the newly current release once through the
  installation's entry point with its own storage selection (`richi --version`,
  which also tells whether that release takes over the socket), and checks that the release is complete and declares support for the map's
  database schema, and that no setup or activation is waiting for recovery.
  Otherwise the map stays on its version, logs the reason once
  and tries again later. This happens, for example, after 1.0.1 rolls itself back
  while the store is at schema 3: 1.0.1 cannot open that store, so the newer map
  keeps serving it until the installation changes again. A restart request while
  the map already runs the current version is ignored.
- A map started by 1.1.0 or earlier cannot follow. After an update by such a
  manager, the first knowledge command that runs the new version, for example
  `richi --version` or `richi project list`, looks for maps once: those the
  installation has registered and the ports `richi map` would use for that
  command's workspace (the configured port and the next ten). `status`, `chat`,
  `config`, `workspace`, `use`, `update`, `setup`, `agents` and `map` do not
  look. While a setup or activation is waiting for recovery, help and
  `richi --version` do not look either: the next knowledge command recovers it
  first and then looks.
  The command never waits for a map: newer maps are asked to switch, and
  an older map is stopped and started again on the new version on the same port
  in the background. Only a command from a terminal without a chat identity
  starts such a replacement. A command from an agent (it has a chat identity and
  may run in a sandbox), a script or a scheduler only asks newer maps to switch;
  the next terminal command, or `richi map`, replaces older maps. An older map
  that itself runs in a terminal (`richi map serve`) is not replaced this way:
  stop it there and start it again, or run `richi map restart`. Each port range
  is looked at once per version, so a command for another workspace's port
  looks at that range too.
- `richi map` keeps its workspace's map current on the same URL. It asks a map of
  the same installation to switch in place; it replaces a map started by 1.1.0 or
  earlier, or one from another installation environment. While a map is
  restarting it waits for it instead of taking its port. A desktop shortcut
  that runs `richi map` therefore always opens the current version.
  A managed map that reports its database keeps its port during restart. Maps
  for other databases can start on a free port while it finishes. Registrations
  from older versions can omit the database, so Richi waits for those too.
  The new version is checked first, and a map is never stopped where no local port can
  be opened. If two installations serve the same store, the one whose
  `richi map` ran last owns the map. Besides the configured port and the next
  ten, `richi map` and `richi map stop` look at the ports where the installation
  has registered a running map and at the port the store's map records beside
  the store (in every installation, managed or not), so the workspace's map is
  found there too (for example one started with another `--port`) instead of a
  second map being started; the map that answers there is checked like any
  other. Each store has one active edit key. Starting a second map by hand
  (`richi map serve`) ends editing in the first map's page. Stopping the first
  process later preserves the key issued by the second.

To stop or restart the selected workspace's map explicitly:

```sh
richi map stop
richi map restart
richi map restart --no-open
```

`stop` reports `stopped` (with `pid`, `version` and whether the process has
`exited`) or `not_running`. When the first port is used by another workspace's
map or by another program, `not_running` carries a `note`; neither is touched.
If this workspace's map cannot be stopped, `stop` reports, with exit code 1,
`refused` with a `reason`: `unverified_process`, `foreign_user`,
`not_permitted` (this environment may not signal or inspect the process, for
example a sandbox), `process_exited`, `changed` (the map kept changing while it
was checked, for example during a restart; run the command again) or `timeout`.
`restart` stops the map and starts the current version on the same URL, or
starts one if none is running; like `richi map` it opens the browser unless
`--no-open` is given.

A map is identified only through its `/api/health` answer: the application, the
process ID it reports and its runtime. Before any signal, and before the storage
it reports is used to start a replacement, Richi checks that this process belongs
to the current user, runs Richi's map server with exactly that runtime and itself
listens on the port that answered. Unrelated programs, unverifiable processes,
answers naming another map's process and other workspaces' maps are never
stopped. `richi map` and `richi map serve --open` reuse or open a running map
only after the same check, so another local user cannot pass off a page of their
own as this workspace's map. Such an answer is neither opened nor joined by a
second map: `richi map` reports `refused` with a `reason` such as
`unverified_process`, and `richi map serve --open` reports that it cannot listen
on the port. Where the environment may not inspect processes (for example a
sandbox), a copy cannot be told apart, so `richi map` refuses with
`not_permitted`; run it from a terminal. Only a development checkout whose
installed launcher speaks another map protocol ([map](INSTALLATION.md#map))
reuses a matching map unchecked, since it cannot check or stop maps at all. Stopping sends `SIGTERM` only: the map closes its port and exits.
Handoff requests use `SIGUSR1` and only reach maps that advertise the
`installation_handoff` capability. A map keeps the lease on its old version until
that code stops running, so cleanup never removes code still in use; versions
released by a handoff are removed by the updater right away or by the next
`update cleanup`. A handoff reads no workspace data beyond what the map itself
reads (to check schema support, the map reads its store's schema number); the
updater still opens no database and reads no workspace configuration. The
registry of running maps lives in `maps/` beside the installation state and
exists only once the installation is managed.

To transition from an older installation without this updater, install the new
wheel once in the original dedicated Python environment and restart all old
Richi processes. They do not yet hold version leases. Subsequent updates use the
CLI. In a managed installation, use `update apply` instead of installing over
the original environment with pip.

The updater refuses to modify system Python, editable installations and
environments containing unrelated packages. Create a dedicated environment using
the [installation guide](INSTALLATION.md). Release checks remain available even
when managed installation is unsupported.

The publication procedure is described in [RELEASING.md](RELEASING.md).

<a id="фоновая-проверка-и-выбор-установки"></a>
## Background checks and installation choice

The [recommended installer command](SETUP.md) enables automatic installation
of compatible stable releases every six hours on a new installation. The
interactive plan for the latest online release includes the same schedule.
Use `--no-auto-update` to skip it. With `--yes`, enabling the schedule requires
`--auto-update`. A local wheel, a pinned version or a manual `pip` install
leaves the schedule off.

Updating Richi or rerunning the installer preserves your update settings.
A rerun that activates a different release or switches Python counts as a
manual change. Automatic installation can pause at the next check until you
confirm the new environment with `richi update auto enable --install`.
This clears the blocked release and resets the interval to six hours. Add
`--interval` with your previous value to keep a custom interval.
If an earlier official installer created your installation and you have never
chosen an update mode, Richi offers automatic updates once after you upgrade.
The first workspace command such as `richi project list` in an interactive
terminal prints a suggestion to standard error. Launcher commands such as
`richi status`, `richi config show` and `richi workspace list`, help, redirected
output and agent calls skip it. Run the suggested command to enable updates
or ignore it to leave your settings unchanged.

The schedule applies to the installation across all workspaces. Check its
status before making changes.

```sh
richi update auto status
```

To check for releases without installing them, register a user task through a
macOS LaunchAgent or Linux `systemd --user`. This also switches an existing
schedule to checks only.

```sh
richi update auto enable --interval 6h
richi update auto status
```

This mode retrieves release information without downloading the wheel or changing
the installed version. `auto status` shows an available release and its installation
command. The user decides when to run `richi update apply` or
`richi update apply --version X.Y.Z`. `richi chat current` also reports a newer
release found by the last check as `update`, read from the stored result without
network access. Agents using the Richi skill run it at every chat start,
mention the update once and never install it themselves. System notifications and
an install button in the map are not implemented yet.

To install compatible releases without confirming each version, explicitly
enable automatic installation on this schedule.

```sh
richi update auto enable --interval 6h --install
```

Without `--install`, `enable` always selects checking only, even if automatic
installation was previously enabled. Older settings without an explicit
`auto_install: true` also permit checking only. `auto status` reports `enabled`
(the schedule) and `auto_install` (permission to install) separately.

```sh
# Turn off automatic installation and keep checking.
richi update auto enable --interval 6h
# Disable background checks and remove the scheduled job.
richi update auto disable
```

The default interval is 6 hours. Whole minutes, hours and days from `15m` through
`7d` are accepted. The system task wakes every 15 minutes; Python checks the next
attempt's due time and exits if it is too early. `enable` resets that time and
allows the next check. A powered-off or sleeping computer cannot check releases;
checks resume when the user's session returns. No persistent process, Codex,
LLM or tokens are required.

To make one attempt under the same due-time and selected-mode rules:

```sh
richi update auto run
```

This command does not bypass a disabled policy or require workspace selection.
The schedule starts the original installation's permanent Python with a cleaned
environment. Background mode does not change SQLite, workspace settings or dev
sources.

A temporary network failure, a timeout while checking Python, or an I/O
error while syncing its files schedules a retry after 15 minutes, then 30 minutes,
doubling up to the chosen interval. No published releases is a normal `no_release`
result. If GitHub sends a longer wait in `Retry-After` or a reset time for
an exhausted API quota, the scheduler waits until that deadline as well.
A rate limit during rollback wheel retrieval does not block the release.

On Linux, systemd limits each background run to 30 minutes. If a slow Python
migration exceeds this limit during preparation, Richi may block the interrupted
release at the next check. Inspect `richi update auto status` before retrying
with `richi update apply` in a terminal.

<a id="защита-при-включённой-автоустановке"></a>
## Safeguards for automatic installation

`--install` uses the same verified wheel and atomic installation as `update apply`.
Running maps follow the installed version as after `update apply`; they restart
themselves, so the background job never becomes their parent. A candidate that
fails verification is blocked until a newer version or an explicit re-enable.
Concurrent attempts are serialized; a manual operation has priority over a
waiting background installation.

`disable` first persists the disabled policy and revokes permission to install,
then removes the system task. If a download has started, the final guard cancels
activation and removes the candidate. An update that completed before disabling
remains installed. If removing the OS task fails, the policy stays disabled and
the command's error explains what needs repair.

Manual rollback pauses automatic installation so it cannot immediately reinstall
the reverted version. An unexpected change of the current installation generation,
including a manual update or rollback through an older launcher, also pauses
automatic installation. Repeating `enable --install` confirms the current state
and resumes it. Plain `enable` returns to checking without installation. Checks
without automatic installation continue after manual version changes.

`status` reports actual OS task registration, the next due time, last outcome,
pause reason and last 20 events. State, policy and journal files live beside the
installation metadata in `installations/`; background process output does not
accumulate in an unbounded log. macOS requires a user GUI launchd session; Linux
requires a running systemd user manager. If such a scheduler is unavailable,
enabling returns an actionable error; explicit `update check` and `update apply`
remain available.
