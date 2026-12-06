# Conditional TTL and knowledge freshness

English | [Русский](FRESHNESS.ru.md)

Richi evaluates record freshness locally with zero LLM calls and stores freshness policies, group rules, per-record overrides and a bounded audit log in the SQLite `metadata` table (compatible with schemas 1–7, without changing `tags[]` or FTS).

`recall`, `brief` and `punisher` evaluate SQLite freshness deterministically inside their read transaction. Local Git-drift checks compare captured `source.git` (and resolvable legacy `git:<commit>:<path>`) anchors against local `HEAD` without checkout, fetch or working-tree writes.

## Automatic classes and exemptions

Records in these states are exempt from calendar aging by default:

- `knowledge_state = 'superseded'` (`class: superseded`);
- `tracker_items` entries with `role = 'todo'` in any state (`class: tracker_todo`);
- completed historical records (`kind` in `task`, `experiment`, `investigation` with `work_state` in `done`, `merged`, `released`) that have no `pending` `decision_card` and no explicit override (`class: historical`);
- `graph_edges` and `relations` without an explicit override (`class: link`, checked for integrity and explicit `source.git` drift only).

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

- `richi freshness confirm` updates `verified_at` to today (UTC) or `--verified-at` with optimistic concurrency (`--expected-updated-at`), preserving full history, `measurements` and `decision_card`. With `--reanchor-git`, `--reason` is required, re-anchoring uses clean committed bytes (`HEAD` or `--rev`), and files deleted in `HEAD` are refused (`file_deleted_in_head`).
- `richi freshness set` manages per-record overrides (`--pin`, `--mode`, `--ttl-days`, `--snooze-days`, `--snooze-until`, `--clear`). Pass `--also-confirm --expected-updated-at TIMESTAMP` to set `verified_at` in the same transaction when empty.
- `richi freshness archive` moves a non-tracker draft `hypothesis` to `superseded`. Confirmed records and tracker items are rejected.

## Manage policies and group rules

Policies inherit top-down: per-record override → project rule → workspace rule → project defaults → workspace defaults → built-in defaults.

```sh
richi freshness policy show --project service-example
richi freshness policy set --workspace --external-days 60 --hypothesis-days 14 --notify-threshold 5
richi freshness policy rule-add core-schemas --project service-example --mode pinned --path "src/schema*.sql" --kind decision --reason "Core storage invariants"
richi freshness policy rule-remove core-schemas --expected-updated-at 2026-01-02T03:04:05.000000Z
```

Use `richi freshness policy show` to inspect effective settings, rules, overrides and any unreadable or future-format (`requires`) rows. `richi freshness policy set`, `richi freshness policy rule-add` and `richi freshness policy rule-remove` write to `metadata` and record the change in `freshness-log:`.

## Prepare a handoff packet for a service chat

```sh
richi freshness handoff --project service-example
richi freshness handoff --ref entry:decision:cache-policy --format json
```

`richi freshness handoff` builds a deterministic review bundle (prompt text or JSON) with exact references, diff statistics, `expected_updated_at` and `richi sources diff` commands for manual or service-chat verification.

## Map view and notifications

Open **Settings → Maintenance → Memory & Freshness** (`#settings/punisher`) in `richi map` to review the queue, inspect local Git diffs, run one-click actions, edit TTL policies and inspect structural Punisher findings. Expired TTL cards stay silent in the workspace notification center until the configured `notify_threshold` or a `decision`/`procedure` Git drift is reached; background hourly disk checks never trigger desktop pushes or Git subprocesses for knowledge freshness. See [Diagnostics](DIAGNOSTICS.md).
