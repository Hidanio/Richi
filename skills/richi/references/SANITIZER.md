# Monitor disk space and experiment leftovers

English | [Русский](SANITIZER.ru.md)

The Sanitizer checks free space on the volume holding the selected workspace's database. It also measures the temporary paths and Git worktrees known to that workspace through experiment cleanup. Files elsewhere on the same volume can also account for a low-space alert.

## Check the current workspace

```sh
richi sanitizer status
richi sanitizer check
```

`status` returns the settings and the most recent saved check. Run `check` to take a fresh measurement. In `last_check`, read `checked_at`, `free_bytes` and `total_bytes` for the volume, and `known_bytes`, `item_count` and `items` for the experiments. Check `items_omitted` for additional rows and `errors` for gaps in coverage. Both `ready` and `review` items can count toward `known_bytes`. Review may reveal unique results that you need to keep.

## Find what else is using space

When you want a disk review that includes files outside registered experiments, run

```sh
richi sanitizer check --discover
```

In the map, open **Files**. The default scan covers known agent folders. Select local disks to include temporary repositories and shared caches. The scan details explain the scope and any limits. Each results page shows up to five paths. Copy a request from a row to discuss that path with an agent. In the review group, **Move to Trash** sends the selected folder to the system trash. You can restore it until you empty the trash. Emptying the trash frees disk space. In the cleanup group, **Delete** permanently removes eligible profile caches and clean linked Git worktrees. Both actions verify the saved path and check for active working directories and experiment registrations. In CLI status, moved rows have `trashed: true` and permanently removed rows have `removed: true`. A new scan refreshes the totals.

For a linked Git worktree, **Files → Trash and recovery instructions** and the `worktree_recovery` field of `richi sanitizer status` keep the original path and the unlock command across scans. Verify the path and the Richi lock reason in `git worktree list --porcelain` from the main repository. After restoring the directory to that path, run the matching unlock command. If you permanently emptied the trash and want to retire the registration, first verify that the path is still absent and that the Git history you need is saved. Then run the matching unlock command and `git worktree remove -- "/original/path"` from the main repository with the actual path.

Richi inspects local paths on this computer and saves the results in the selected workspace. Open **Settings → Maintenance → Sanitizer** or run `richi sanitizer status` to see the saved report. The top-level `disk_scan` includes the scan time in `checked_at`, a recommendation and reason for each path in `items`, and a `prompt` you can copy to your agent. Check the report's coverage and measurement errors before estimating how much space you could reclaim. Ask for approval of the exact paths before removing anything.

Background checks, `richi sanitizer check` and `richi sanitizer check --notify` measure free space and registered experiment paths. Run `--discover` again when you want to refresh the broader report.

On supported platforms, the report labels shared developer caches separately, including Go build output, linter caches and Python bytecode. Regular builds can also use these caches. Discovery leaves the experiment registry untouched. Selecting rows on the map adds their paths to the agent prompt. For an item already registered in an experiment, use its current `richi cleanup report EXPERIMENT` proposal and obtain explicit approval before applying it. Review each independently discovered path separately with the user and obtain approval for the exact path and action.

The manual report includes standalone Git repositories in temporary directories. Changed or ignored files, a stash, linked worktrees and commits outside cached remote branches are reasons to keep a repository. Even a clean clone needs independent confirmation that its history is saved and its task has finished. The check uses local Git information and leaves the repository in place.

The map and `disk_scan.duplicate_files` also show groups of identical temporary files of at least 32 MiB. The manual scan compares SHA-256 digests of files of equal size, counts hard links once and reports incomplete coverage when it reaches its limits. A group's logical size does not establish how much disk space removal would release.

## Task files and directory growth

Choose an experiment when finishing a task on the board, or pass its ID with `tracker finish --experiment`. The task history keeps a snapshot. Sanitizer and the `task_files` field of `richi sanitizer status` show the latest 20 task reviews. Working directories of visible user processes and possible outputs appear first. Request a fresh experiment report before cleanup.

By default, an increase of at least 1 decimal GB in a directory's allocated space triggers an alert. Richi compares complete measurements of the same directory. To allow for scheduling delays, the comparison window spans the configured interval plus one hour. Hourly checks use a two-hour window. With a five-hour interval, Richi can compare measurements up to six hours apart.

Richi compares complete readings from all checks. Checks without `--notify` have their own history. Background jobs and manual runs with `--notify` share a second history. Each holds up to 26 readings. When a history overflows, Richi keeps the latest reading of each size. If there are still too many, it keeps the minimum size for each time bucket and the latest reading. An older minimum can expire before another reading from the same bucket, so growth estimates can be less precise after compaction.

Background checks cover registered directories. Manual discovery also compares directories from the disk report. In `richi sanitizer status`, `growth.window_seconds` shows the window used for the last check. Each finding in `growth.items` includes the path, size change and actual elapsed time.

```sh
richi sanitizer configure --growth-gb 1
richi notifications list
```

## Set the background check interval and thresholds

Each workspace has its own interval. New and existing schedules default to one hour. To enable checks every five hours without changing the alert thresholds, run

```sh
richi sanitizer configure --enable --interval-hours 5
```

`--interval-hours` accepts a whole number of hours from 1 to 596523. To change an active schedule, pass the interval alone. If background checks are off, Richi saves the interval for the next `--enable`. Check `enabled` and `interval_hours` in the status output.

```sh
richi sanitizer configure --interval-hours 3
richi sanitizer status
```

If the scheduler does not confirm a change, `schedule_pending: true` in the status means the saved settings may differ from the active timer. Check the settings in the map and select **Save** to apply them again. From the CLI, retry the command after reconnecting or run `richi sanitizer configure --disable`. Richi checks the job files against the saved and requested schedules and refuses to replace files with unrelated edits.

Supply at least one setting per command. Omitted settings keep their current values.

By default, free space below 20 GB triggers `low_disk`. Known leftovers totaling 5 GB or more trigger `large_leftovers`. Thresholds use decimal GB (1 GB = 1,000,000,000 bytes) and can include a fraction. Set an individual threshold to zero to disable it.

```sh
richi sanitizer configure --enable --min-free-gb 20 --leftover-gb 5
```

When enabled, the user's launchd job on macOS or systemd timer on Linux checks at login and then at the configured interval while the user session is running. It works with the map closed. The check runs locally and uses zero model tokens. To request an immediate local notification while monitoring is enabled, run

```sh
richi sanitizer check --notify
```

An `alert` lists the triggered `reasons` and a suggested `prompt` for reviewing them. Notification delivery can be `pending`, `submitted` (accepted by the OS) or `failed`. For a failure, read `delivery_error`. Desktop notification settings control whether a submitted alert is displayed.

To disable only the leftover alert, set its threshold to zero. To stop all background checks and keep the interval and thresholds for next time, use `--disable`.

```sh
richi sanitizer configure --leftover-gb 0
richi sanitizer configure --disable
```

On macOS, if a launchd job cannot read a development checkout in Documents or Desktop, use a checkout under `~/Library/Application Support/Richi/` and point the development runtime there. The system’s privacy settings can stay enabled.

<a id="map-sanitizer"></a>
## Use the map

Launch the map with `richi map` and open **Settings → Maintenance → Sanitizer** (`#settings/sanitizer`). Choose the scan scope, then select **Check now**. The report shows when the scan ran, which directories it covered, and the size and recommendation for each path. Select paths to copy a prompt about those items, or leave all paths unchecked to copy the prompt for the whole report. The space shown for candidates is an estimate based on allocated blocks. Shared blocks and links affect how much space removal would free.

While the map scans, it shows the current phase, elapsed time, directories visited and paths found. During discovery the total number of directories is unknown. When Richi starts sizing the results, the bar shows how many paths it has processed out of the known total. Refreshing the page reconnects to the running check. A partial report lists the limits the scan reached.

On the **Growth and thresholds** tab, open **Background checks and thresholds**. Set the interval in hours and select **Save**. You can also change the minimum free space, leftover file threshold and directory growth threshold here.

When you open the map after a background alert, its banner links to this report. Choose **Copy prompt for alert** and paste the prompt into your chosen chat. Opening the alert does not start an agent. To inspect an experiment from the CLI, run

```sh
richi cleanup report EXPERIMENT
```

Review individual paths, sizes and reasons with the user. Removing files requires the user's separate approval of exact paths and the current cleanup proposal. [Experiment cleanup](CLEANUP.md)
