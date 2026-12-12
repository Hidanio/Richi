# Conditional TTL and knowledge freshness

English | [Русский](FRESHNESS.ru.md)

Richi evaluates record freshness locally with zero LLM calls and stores freshness policies, group rules, per-record overrides and a bounded audit log in the SQLite `metadata` table (compatible with schemas 1–8, without changing `tags[]` or FTS).

`recall`, `brief` and `punisher` evaluate SQLite freshness deterministically inside their read transaction. Local Git-drift checks compare captured `source.git` (and resolvable legacy `git:<commit>:<path>`) anchors against local `HEAD` without checkout, fetch or working-tree writes.

An expired card remains available with its original observations. When a scenario passes a `memory.brief` or `memory.recall` summary into a planning step, the text flags evidence that needs rechecking before use. The full brief cards in `data.cards` carry the reasons. A recall step lists the affected references in `data.recheck_refs`. Historical trial results still apply to the stated sample and conditions. Check the current source before using them to plan a rollout.

## Automatic classes and exemptions

Records in these states are exempt from calendar aging by default:

- `knowledge_state = 'superseded'` (`class: superseded`);
- `tracker_items` entries with `role = 'todo'` (`class: tracker_todo`) and active `hypothesis` board tasks with `role = 'task'` (`class: tracker_task`);
- versioned `artifact` entities managed by `richi artifact put` without an explicit override (`class: artifact`);
- completed historical records (`kind` in `task`, `experiment`, `investigation` with `work_state` in `done`, `merged`, `released`) that have no `pending` `decision_card` and no explicit override (`class: historical`);
- `graph_edges` and `relations` without an explicit override (`class: link`, checked for invalid/future dates and explicit Git-anchor drift on `edge:<id>`).

Live records fall into four built-in classes unless a rule or override sets an explicit mode:

| Class | Default mode | Default TTL | Anchor date |
|---|---|---|---|
| `hypothesis_quarantine` | `calendar` | 14 days | `verified_at`, else UTC `updated_at` |
| `code_git` | `git_only` | none | `verified_at` (Git bytes control drift) |
| `external` | `calendar` | 90 days | `verified_at` |
| `living_confirmed` | `calendar` | 180 days | `verified_at` |

Calendar expiration triggers when `age_days >= ttl_days` in UTC. A `pinned` override disables calendar aging permanently while keeping `git_drift` active when attached code changes. An active snooze suppresses calendar aging strictly while `as_of < snooze_until`.

## Inspect freshness and Git drift

```sh
richi freshness status --project service-example
richi freshness status --project service-example --check-git
richi freshness show entry:decision:cache-policy --check-git
```

`richi freshness status` prints summary counts and a budgeted queue of actionable records with their `expected_updated_at`. Add `--check-git` to run a bounded local Git-drift comparison against `HEAD` and update the workspace `.freshness.json` sidecar cache. `richi freshness show` prints the full evaluation, inheritance source and Git checks for one `entry:`, `entity:` or `edge:` reference.

## Confirm, pin, snooze or archive in one command

```sh
richi freshness confirm entry:fact:api-limits --expected-updated-at 2026-01-02T03:04:05.000000Z
richi freshness confirm entry:decision:cache-policy --expected-updated-at 2026-01-02T03:04:05.000000Z --reanchor-git --reason "Comment-only refactor verified"
richi freshness set entry:decision:core-invariant --pin --reason "Architectural invariant"
richi freshness set entry:note:draft-idea --snooze-days 30 --reason "Revisit after release"
richi freshness set entry:decision:core-invariant --clear
richi freshness archive entry:note:stale-hypothesis --expected-updated-at 2026-01-02T03:04:05.000000Z --reason "Superseded hypothesis"
```

- `richi freshness confirm` updates `verified_at` to today (UTC) or `--verified-at` with optimistic concurrency (`--expected-updated-at`), preserving full history, `reference`, `measurements`, `locator` and `decision_card`. Plain `confirm` checks attached Git anchors against local `HEAD` and refuses drifted or deleted files (`git_drift_requires_reanchor`, `file_deleted_in_head`). With `--reanchor-git`, `--reason` is required and structured `source.git` anchors are updated to clean committed bytes (`HEAD` or `--rev`); drifted legacy `git:<commit>:<path>` references must be replaced via `richi sources capture` and `put`.
- `richi freshness set` manages per-record overrides (`--pin`, `--unpin`, `--mode`, `--ttl-days`, `--snooze-days`, `--snooze-until`, `--clear-snooze`, `--clear`). Pass `--also-confirm --expected-updated-at TIMESTAMP` to set `verified_at` in the same transaction when empty.
- `richi freshness archive` moves a non-tracker draft `hypothesis` to `superseded`. Confirmed records and tracker items are rejected.

## Manage policies and group rules

Policies inherit top-down: per-record override → project rule → workspace rule → project defaults → workspace defaults → built-in defaults.

```sh
richi freshness policy show --project service-example
richi freshness policy set --workspace --external-days 60 --hypothesis-days 14 --notify-threshold 5
richi freshness policy set --project service-example --code-git-mode git_and_calendar --code-git-days 120
richi freshness policy set --project service-example --clear-code-git-days
richi freshness policy reset --project service-example
richi freshness policy rule-add core-schemas --project service-example --mode pinned --path "src/schema*.sql" --kind decision --reason "Core storage invariants"
richi freshness policy rule-remove core-schemas --expected-updated-at 2026-01-02T03:04:05.000000Z
```

Use `richi freshness policy show` to inspect effective settings, rules, overrides and any unreadable or future-format (`requires`) rows. `richi freshness policy set`, `richi freshness policy reset`, `richi freshness policy rule-add` and `richi freshness policy rule-remove` write to `metadata` and record the change in `freshness-log:`.

## Prepare a handoff packet for a service chat

```sh
richi freshness handoff --project service-example
richi freshness handoff --ref entry:decision:cache-policy --format json
```

`richi freshness handoff` builds a deterministic review bundle (prompt text or JSON) with exact references, diff statistics, `expected_updated_at` and `richi sources diff` commands for manual or service-chat verification.

## Map view and notifications

Open **Settings → Maintenance → Memory & Freshness** (`#settings/punisher`) in `richi map` to review the queue, inspect local Git diffs, run one-click actions, edit TTL policies and inspect structural Punisher findings. Expired TTL cards stay silent in the workspace notification center until the configured `notify_threshold` or a `decision`/`procedure` Git drift is reached. At any configured interval, background disk checks neither send desktop notifications about knowledge freshness nor run Git to check it. See [Diagnostics](DIAGNOSTICS.md).
