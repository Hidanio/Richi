# Scenario review feedback, sharing and evaluation

English | [Русский](SCENARIOS_EVAL.ru.md)

This reference covers post-run scenario operations: recording finding verdicts
and false-positive patterns, pinning comparison baselines, inspecting run
metrics, forking runs, exporting/importing scenarios across repositories, and
running fixed-commit golden evaluations. For core authoring and step-by-step
execution, see [SCENARIOS.md](SCENARIOS.md).

## Record review feedback and false-positive patterns

List canonical finding IDs (`f:<12-hex>`) with `scenario status`, then record
verdicts (`actionable_bug`, `valid_nit`, `false_positive`) and resolutions
(`open`, `fixed`, `wont_fix`, `unreviewed_dismissed`):

```sh
richi --compact-json scenario status run-review-20261127-0001 --findings
richi --compact-json --project-path /path/to/service-example scenario feedback run-review-20261127-0001 \
  --finding f:a1b2c3d4e5f6 --verdict actionable_bug --resolution fixed --note 'Added None check'
richi --compact-json --project-path /path/to/service-example scenario feedback run-review-20261127-0001 \
  --finding f:b2c3d4e5f6a1 --verdict false_positive --resolution wont_fix \
  --remember-pattern --scope-path src/cache --safety-condition 'Caller validates non-empty key before lookup' \
  --rev 2222222222222222222222222222222222222222 --note 'Intentional cache fallback'
richi --compact-json --project-path /path/to/service-example scenario feedback run-review-20261127-0001 --batch - <<'EOF'
[{"finding_id":"f:a1b2c3d4e5f6","verdict":"actionable_bug","resolution":"fixed"},{"finding_id":"f:c3d4e5f6a1b2","verdict":"valid_nit","resolution":"wont_fix"}]
EOF
```

- `--remember-pattern` (CLI only, not exposed in `richi map`) stores a scoped
  confirmed `fact` entry for future `memory.brief` (`include_learnings: true`)
  steps. It requires `--verdict false_positive`, 1–10 `--scope-path` relative
  prefixes, `--safety-condition` (10–500 chars), optional `--rev REV`
  (records the commit where the pattern was verified),
  optional `--title TEXT` (<= 180 chars), and an optional single-line `--note`
  (<= 500 chars; <= 1000 chars without `--remember-pattern`).
  Richi resolves branch names, expressions such as `HEAD~1`, and short SHAs
  when you submit feedback. A full commit ID may refer to a commit
  outside the local clone.
  Confirming the same pattern again retains its sources, tags, and any omitted
  title, revision or rationale. If the combined evidence exceeds the storage
  limit, the entire feedback request fails.
- For plain verdict triage, check the response for `unmatched_finding_ids`
  (unknown or mistyped finding IDs exit 0 without matching extracted findings;
  with `--remember-pattern`, an unknown finding ID exits 1 with `not_found`).
  Feedback is blocked on `eval` runs (`prod` and `fork` runs accept feedback);
  `--remember-pattern` and Review Hub aggregation apply to `prod` runs only.

## Pin baselines and inspect execution metrics

```sh
richi --compact-json scenario baseline run-review-20261127-0001
richi --compact-json scenario baseline run-review-20261127-0001 --clear
richi --compact-json scenario stats --scenario review --project service-example --last 20 --kind prod
richi --compact-json scenario review-hub --project service-example --limit 30
```

- `scenario baseline` pins (or clears with `--clear`) a completed `prod` run as
  the reference for `compare` steps in the same `(scenario_id, project_id)`
  scope. `eval` and `fork` runs cannot be pinned.
  An `as_of_commit` comparison uses the step's explicit `baseline_run` if it
  completed by the cutoff, otherwise the most recently created eligible
  production run. Live pins and later task links do not change this selection.
  For older runs, completion is inferred from the finish times of all steps.
  Runs without enough timing evidence are excluded.
- `scenario stats` aggregates completion rate, first-pass rate, p50 durations,
  rejection counts, and top failure/blocked reasons across runs (`--kind`:
  `prod`, `eval`, `fork`, or `all`; `--last` 1–200; optional `--version`).
  A completed run passes on the first try if it had no rejected reports and no
  retries after failure. Each granted retry of a failed step consumes one of
  its `retry.max` retries. Lease transfers and recovery of blocked steps
  preserve this budget. Duration ends when the run reaches `done`.
  For a fork, first-pass rate includes the history of the frozen results it
  uses. Step executions, report rejections, and working or waiting time belong
  to the run that performed the work. With `--kind all`, a copied step counts
  once at its source. Reopening a frozen failure adds a local execution and
  retains the remaining retry budget. For older forks with a pruned journal,
  steps or durations whose origin cannot be determined are omitted.
  Richi can recover a reopened step's local rejection count from the parent's
  unchanged failure. When only a lower bound is available, both the step and
  the stats response include `rejections_incomplete: true`, including for `--kind all`.
  For older runs Richi uses the last finished step and recovers retries from
  the journal. If the journal was pruned it retains the older claim-based estimate.
- `scenario review-hub` returns a read-only Review Hub snapshot (`--project ID`
  or global `--project-path PATH`; `--limit` 1–200): `kpis` (signal mix, open
  `P0`/`P1` blockers, per-step signal rates, disprove critic yield, and
  unbounded project-scoped `kpis.fp_health` with `total`, `fresh`, `stale`),
  deduplicated `findings` (`likely_fixed` sorted after live findings), and up to
  50 `fp_patterns`.

## Fork a run from a mid-DAG step

```sh
richi --compact-json scenario fork run-review-20261127-0001 --from validate --dry-run
richi --compact-json scenario fork run-review-20261127-0001 --from validate --use-latest
```

- `scenario fork` freezes compatible terminal upstream steps strictly by DAG
  `needs` and recomputes `--from`, all its descendants, and any non-terminal,
  missing or shape-changed sibling branches (plus their descendants), returning
  `run_id` (when committed), `parent_run_id`, `fork_from`, `frozen_steps` and
  `recompute_steps`. Selecting a block reruns every step inside it, including
  nested blocks. Completed steps before the block stay frozen. Preview the
  split with `--dry-run` before writing.
- Pass `--use-latest` to apply the newest saved scenario definition instead of
  the source run's frozen snapshot. A reused report must satisfy the new
  required output fields, their types and required files. Richi also compares
  prerequisites, conditions, executable parameters after substitution, executor
  settings and report checks. Changed or unverifiable work must run again.
  A frozen matrix
  must contain the same indexed combinations. Richi reuses human approval
  only when it can verify the same rendered question or checklist and answer
  rules from frozen inputs and reports. If a prerequisite fails a check,
  preview and execution identify the producing step.
  Fork from that step to recompute its result.
- Forking a `prod` run creates an isolated `run_kind='fork'` run with
  `task_entry_id` null (no task entry created, and `memory.record` downgraded to
  isolated `"hypothesis"` entries without modifying `false-positive` or
  out-of-scope entries). Forking an `eval` run preserves `run_kind='eval'`,
  `case_id`, `memory_mode`, `current_fp`, `commit_time`, `base_rev`, and
  `head_rev`.

## Export and import shared scenarios (2-step trust flow)

Always share repository scenarios (`.richi/scenarios/*.json`) through
`scenario export` (`--out` writes the portable `definition` JSON) and
`scenario import` rather than `scenario apply`, so every executable and prompt
element stays pinned to a reviewed SHA-256 digest:

```sh
richi --compact-json scenario export review --out .richi/scenarios/review.json
richi --compact-json scenario import .richi/scenarios/review.json --project service-example --inspect
richi --compact-json scenario import .richi/scenarios/review.json --project service-example \
  --trust-sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
```

1. **Step 1 — Read-only preview (`--inspect`)**: run
   `scenario import FILE --project ID --inspect` (or `--global --inspect`). Richi
   opens the store read-only (`exit 0`) and returns `sha256`, `requires_trust`,
   `already_trusted` and `security_summary` covering all `sub_scenarios`,
   commands, skills, instructions, memory reads/writes, human prompts, secrets,
   checks, conditions/matrices, inputs, metadata and layout. Calling `scenario import`
   without `--inspect` or `--trust-sha256` on an unapproved file fails with
   `code: "trust_required"` (`exit 1` on `stderr`).
2. **Step 2 — Explicit user approval**: show the summary to the user. Only
   after the user approves it, re-run `scenario import` with the exact 64-hex
   `--trust-sha256` (`digest_mismatch` if the file changed; add `--replace` to
   update an existing ID). Trust is bound to `(scope, project_id, sha256)`;
   never trust an unreviewed file.

## Manage fixed-commit golden cases and run evals

Golden bug cases pin fixed Git commit SHAs (7–64 hex characters, never floating
branch names) so review scenarios can be measured reproducibly:

```sh
richi --compact-json scenario golden add --json - <<'EOF'
{"id":"auth-bug-1","title":"Session None dereference","project_id":"service-example","base_rev":"1111111111111111111111111111111111111111","head_rev":"2222222222222222222222222222222222222222","commit_time":"2026-11-20T12:00:00Z","expected_bugs":[{"id":"nil-session","file":"src/auth.py","line_range":[40,45],"symbols":["session"],"description":"Missing None check before session.user"}],"known_traps":[{"id":"safe-fallback","file":"src/cache.py","line_range":[10,18],"symbols":["cache_get"],"description":"Intentional fallback"}]}
EOF
richi --compact-json scenario golden list --project service-example
richi --compact-json scenario golden remove auth-bug-1 --project service-example
```

Each case (<= 64 KiB) is scoped globally (`--global`) or per project
(`project_id` in JSON or `--project ID`), so identical IDs can coexist across
projects (`scenario golden remove` requires the matching `--project ID` or
`--global` flag). A case requires 1–50 `expected_bugs` and 0–50 `known_traps`;
each item needs a repo-relative `file` plus `line_range` (`[start, end]`)
and/or `symbols`. Optional `commit_time` (ISO-8601 UTC with timezone) gates
`as_of_commit` and `with_fp_only` memory visibility.

Start an isolated evaluation run, execute its steps (`scenario next RUN --claim`
and `scenario report` with `--project-path`), and then score it:

```sh
richi --compact-json --project-path /path/to/service-example scenario eval bug-hunt --case auth-bug-1 --memory-mode clean
richi --compact-json --project-path /path/to/service-example scenario eval bug-hunt --case auth-bug-1 --memory-mode with_fp_only --current-fp
# Execute all ready steps of the returned eval run_id with --project-path before scoring:
richi --compact-json scenario eval bug-hunt --case auth-bug-1 --score run-bug-hunt-20261127-0001
richi --compact-json scenario eval bug-hunt --case auth-bug-1 --score run-bug-hunt-20261127-0002 --compare-run run-bug-hunt-20261127-0001
```

| `--memory-mode` | What `memory.recall` / `memory.brief` see during the eval run |
|---|---|
| `clean` (default) | Memory reads omitted; measures prompt/scenario quality with zero prior memory |
| `as_of_commit` | Memory entries/edges and FP patterns visible on or before `commit_time` whose `created_rev` is an ancestor of `head_rev` (no future leakage) |
| `with_fp_only` | Scoped false-positive patterns only. Richi checks the entry date and any recorded Git revision. |

In `as_of_commit`, lexical retrieval scans the eligible records. Live FTS5
statistics would let newer cards affect the shortlist. The same cutoff applies
to issue keys, word frequencies and the number of records used for the coverage
threshold. Historical search ignores stored questions without timestamps and
can still use vectors of eligible cards. Only report versions created by the
cutoff qualify. Their publication projects determine historical membership.
Manual links have no date and do not count. A result filter such as `kinds`
leaves the issue key dictionary and corpus statistics intact.
Large historical searches may take longer. The step preserves its
original output. Links in the run window open current cards, which can differ
from the evidence available to the run.

Pass `--current-fp` with `as_of_commit` or `with_fp_only` (rejected with
`clean`) to explicitly evaluate current active false-positive patterns against
historical golden commits (`current_fp: true` in run and score output).
This flag lifts the entry date cutoff for FP learnings in `memory.brief`.
Ordinary search results in both steps retain the historical cutoff. A recorded `created_rev` must still
resolve to the pinned head or an ancestor. Patterns without a recorded
revision use their entry date under the selected mode. Historical evaluations
exclude older patterns whose recorded revision is a symbolic name or short SHA.
To include one, confirm the pattern again with the original commit ID.
Eval runs keep `task_entry_id` null, validate `findings_grounded` against the
pinned `head_rev` commit snapshot, run `memory.record` in dry-run mode
(`simulated_eval`), and score 1-to-1 severity-agnostic matches plus
`extra_unjudged` and `--compare-run` paired bug diffs (`newly_caught`,
`regressed_missed`).


A golden case supplies its base SHA, head SHA and comparison range to text inputs
named `base`, `branch` and `target`. An explicit value for one of these inputs must
match the case. Custom definitions can assign a string or text input an
`eval_role` of `base`, `head` or `range`. Use `"eval_role": "input"` when a field
with a conventional name takes an ordinary user value. The built-in
`review` instructs the agent to read the historical diff in eval
and the working-tree or branch diff in an ordinary run.
In `deep-review`, each reviewer receives the golden range, including agents
working in an independent chat. When a result from an earlier built-in review
template may describe the working tree, its score identifies the affected steps
in `target_notice`. Forks retain the notice for reused results. In
`engineering-research`, `question` (`"eval_role": "input"`) names the research question or suite to measure during eval.
The same input roles apply to embedded blocks. A block with a Git role receives
the case revision when its caller omits the argument. An explicit argument must
match that revision before the block can issue work. To rerun an old embedded
review whose target cannot be established, fork from the block with `--use-latest`.

Both sides of a comparison require an eval run pinned to the same golden case,
scope and Git revisions. A fork of an eval retains this information. Each
score response includes `labels_sha256` for the current expected bugs and
known traps. Updating these labels recalculates the score for existing findings.
Save the labels with the score when an earlier assessment needs to be reproduced.
A comparison includes `result.run_status` and `baseline_run_status`. If either
run is unfinished, its score is provisional. The response includes
`result.warning` for the current run or `baseline_warning` for the baseline.
