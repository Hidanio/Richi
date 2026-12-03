# Monitor disk space and experiment leftovers

English | [Русский](SANITIZER.ru.md)

The Sanitizer checks free space on the volume holding the selected workspace's database. It also measures the temporary paths and Git worktrees known to that workspace through experiment cleanup. Files elsewhere on the same volume can also account for a low-space alert.

## Check the current workspace

```sh
richi sanitizer status
richi sanitizer check
```

`status` returns the settings and the most recent saved check. Run `check` to take a fresh measurement. In `last_check`, read `checked_at`, `free_bytes` and `total_bytes` for the volume, and `known_bytes`, `item_count` and `items` for the experiments. Check `items_omitted` for additional rows and `errors` for gaps in coverage. Both `ready` and `review` items can count toward `known_bytes`. Review may reveal unique results that you need to keep.

## Enable hourly checks

```sh
richi sanitizer configure --enable --min-free-gb 20 --leftover-gb 5
```

Free space below 20 GB triggers `low_disk` by default. Known leftovers totaling 5 GB or more trigger `large_leftovers`. Values are decimal GB (1 GB = 1,000,000,000 bytes) and can include a fraction. Set an individual threshold to zero to disable it. Supply at least one setting per command. Omitted settings keep their current values.

```sh
richi sanitizer configure --leftover-gb 0
richi sanitizer configure --disable
```

When enabled, the user's launchd job on macOS or systemd timer on Linux checks at login and then hourly while the user session is running. It works with the map closed. The check runs locally and uses zero model tokens. To request an immediate local notification while monitoring is enabled, run:

```sh
richi sanitizer check --notify
```

An `alert` lists the triggered `reasons` and a suggested `prompt` for reviewing them. Notification delivery can be `pending`, `submitted` (accepted by the OS) or `failed`. For a failure, read `delivery_error`. Desktop notification settings control whether a submitted alert is displayed.

On macOS, if a launchd job cannot read a development checkout in Documents or Desktop, use a checkout under `~/Library/Application Support/Richi/` and point the development runtime there. The system’s privacy settings can stay enabled.

<a id="map-sanitizer"></a>
## Use the map

Open **Settings → Maintenance → Sanitizer** (`#settings/sanitizer`). Punisher in the same group reviews memory quality. Launch the map with `richi map` to change the two thresholds, turn background checks on or off, or choose **Check now**. The report lists the latest check time, free space and known paths with their sizes and reasons.

When you open the map after a background alert, its banner links to this report. Choose **Copy prompt for agent** and paste the prompt into your chosen chat. Opening the alert does not start an agent. To inspect an experiment from the CLI, run

```sh
richi cleanup report EXPERIMENT
```

Review individual paths, sizes and reasons with the user. Removing files requires the user's separate approval of exact paths and the current cleanup proposal. [Experiment cleanup](CLEANUP.md)
