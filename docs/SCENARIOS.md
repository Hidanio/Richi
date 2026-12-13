# Scenarios in Richi

English | [Русский](SCENARIOS.ru.md)

Scenarios turn repeatable multi-step agent work—code reviews, release checks,
investigations, bug hunts, and regression checks—into structured procedures
backed by Richi memory, explicit step dependencies, human gates, and verified
step reports.

| Mechanism | Purpose | Loaded / executed |
|---|---|---|
| **Standing rule** | Short constraint that applies in every relevant chat | Always loaded via `rules show`; may recommend a scenario |
| **`procedure` entry** | Reference recipe stored as searchable knowledge | Retrieved via `recall` or `tools get` as evidence |
| **Scenario** | Executable multi-step DAG with state, leases and report checks | Started only on user request or confirmation via `scenario run` |

## How scenarios work

- **The agent executes in chat; Richi owns state and checks.** Richi never
  runs shell commands or spawns agents itself. The agent starts a run, claims
  ready steps one by one, executes them within its own sandbox and approvals,
  and submits JSON reports for validation.
- **Extensible building blocks.** Run `richi scenario catalog` to inspect active
  platform capabilities, step blocks (`available` / `authorable` flags), report
  checks and domain views, and `richi scenario templates` to list the built-in
  templates shipped with Richi. Scenarios tagged `"block"` act as reusable step
  presets, and a `"scenario"` step embeds another scenario into the parent DAG
  (compiled into a single flat run up to nesting depth 5 and 100 steps, with the
  block step exposing aggregated `summary`, `status`, `data`, `files` and
  `artifacts`). A `"storage"` step runs custom Richi Artifact Store
  (`/#storage`) operations with auto-injected live HEAD version context
  (`step.storage.recommended_base`, `step.storage.commands.put_stdin`) and an
  optional `artifacts_required` check.
- **Safe templating and secrets.** `{{path | filter}}` expressions and `if`
  conditions are parsed without `eval`. Every substitution inside
  `command.params.command` must end with `| shell`. Inputs of type `secret`
  are supplied via `--secret-env KEY=ENV_VAR` at `run` or claim time (preferred
  over `--secret` so values stay out of `argv`) and are never written to SQLite,
  task entries or logs.
- **Run records and journal.** Every production run (`run_kind='prod'`) creates
  a `hypothesis` `task` entry tagged `scenario-run` that updates on milestone
  transitions; `eval` and `fork` runs keep `task_entry_id` null so isolated
  experiments do not pollute the knowledge graph. Every definition edit and run
  event is logged in `scenario_events` (`richi scenario log`).

## Quickstart

New stores start on schema 8; run `richi migrate` first only if upgrading a
schema 1–7 database (it backs up SQLite before upgrading). In an initialized
workspace with a registered project, the built-in `review` template in
`depth=fast` mode requires no extra skills:

```sh
richi scenario plan review --input depth=fast
richi --project-path /path/to/service-example scenario run review --input depth=fast
# Substitute the run_id returned by scenario run:
richi --project-path /path/to/service-example scenario next run-review-20261127-0001 --claim
richi --project-path /path/to/service-example scenario report run-review-20261127-0001 fast_check --json - <<'EOF'
{"status":"done","summary":"Checked current diff; no issues found.","data":{"findings":[]}}
EOF
richi --project-path /path/to/service-example scenario answer run-review-20261127-0001 decision approve_as_is --comment 'Verified'
```

## Scenarios in `richi map`

Open `richi map` and select the **Scenarios** tab. Five views organize the
workflow:

- **Review**: review-run overview, finding inbox across runs, false-positive
  pattern list, and direct triage controls (`actionable_bug`, `valid_nit`,
  `false_positive` + `wont_fix`, `fixed`/`open`) when the page was opened by
  `richi map` (a bookmarked page queues verdicts into a read-only cart copying
  `richi scenario feedback <run_id> --batch -`). Full resolutions
  (`unreviewed_dismissed`, `wont_fix` on valid findings, notes) and
  `--remember-pattern` (CLI only; `richi map` never writes memory entries) are
  recorded via `richi scenario feedback`.
- **Runs**: active and completed runs grouped by backlog task (plus an unlinked
  runs section with 1-click task attachment or creation via
  `richi scenario link-task`), step status timeline, expandable run summaries
  inside `/tracker` and `/board` task cards, links to the run's `task` node on
  the graph, and copyable `richi scenario answer` commands for waiting human
  gates (gates are answered in chat, not in the browser).
- **Scenarios**: catalog of global, project and built-in definitions grouped by
  category (`onboarding`, `development`, `review`, `research`, custom categories
  managed via `richi scenario category list` / `add` / `update` / `remove` with
  optional `--clear-scenarios`, and a collapsible `system` maintenance tray for
  `knowledge-validation` and `workspace-hygiene`) plus a
  visual DAG and list editor (including extracting selected steps into reusable
  blocks and unpacking a `scenario` block node into editable steps). If another
  step reads the combined result of a block, edit that reference before
  unpacking. Dependencies expressed in `needs` carry over to the unpacked steps.
  A page opened by `richi map` saves definitions and categories directly; a
  bookmarked page composes `richi scenario apply` and `richi scenario category`
  commands instead.

  | Category | Built-in templates | Typical use |
  |---|---|---|
  | `onboarding` | `onboarding`, `project-onboarding` | Interactive tour of all Richi capabilities (with the live `/onboarding` visual cockpit) for new installs, plus repository onboarding, command smoke-verification, `/#storage` architecture dossier & file-grounded initial knowledge base |
  | `development` | `feature-development`, `release-notes` | Spec-driven feature delivery (`code-explorer` trace, 2–3 architecture options in `/#storage`, Red-Green TDD, Default-FAIL verification, embedded two-stage `block-grounded-review`) and release readiness with `git diff` breaking-change audit & `/#storage` changelogs |
  | `review` | `review`, `deep-review`, `bug-hunt` | Effort-scaled diff & PR review (`depth=fast` pre-commit check or `depth=standard` parallel specialist lenses + `>= 80` confidence validator), 9-stage adversarial code & architecture debates in `/#storage`, and orthogonal-trajectory bug hunts with Red-Green remediation |
  | `research` | `engineering-research`, `incident-triage` | Effort-scaled research & baseline benchmarks (`baseline_only` / `standard` / `deep` parallel scouts, `/#storage` traces, `compare` baseline deltas, Citation & Pre-mortem critic) and systematic incident debugging (competing-hypothesis RCA, 3-attempt circuit breaker) |
  | `system` | `knowledge-validation`, `workspace-hygiene` | Periodic Richi maintenance (run in a dedicated clean service chat): unified Gate-D4 conditional TTL, Git-drift, contradiction, hypothesis-quarantine & CAS deduplication audit, plus SQLite / `/#storage` (`verify`/`repack`/`backup`) / worktree cleanup |

- **Blocks**: library of reusable step sequences (`tags: ["block"]`, including
  built-in blocks `block-context-preflight`, `block-grounded-review` and
  `block-evidence-anchor`),
  block authoring, inserting a block into a scenario as a linked `scenario` step
  or unpacked steps, and portable `.json` export/import with surface inspection
  (copying `richi scenario import --inspect` / `--trust-sha256` on a bookmarked
  page).
- **Journal**: newest-first feed of definition edits and run lifecycle events.

## Operator controls and safety

- **Lifecycle hooks.** Richi's Claude Code and Cursor `SessionStart` hooks
  report active scenario runs after the chat has bound a workspace. Before binding,
  choose a workspace to receive run reminders. Bound chats see their active runs (`active_scenarios`) and
  terminal-started runs awaiting adoption (`unclaimed_runs`) automatically. You can also
  wire optional client hooks (`Stop`, which reminds the agent to finish claimed
  steps up to `--max-continuations`, default 5, and `PreCompact` handoff) with
  `richi scenario hook` (`--format` accepts any configured agent ID or hook
  protocol name from `agents.HOOK_PROTOCOLS`, such as `hook-specific-output`,
  `cursor-v1`, `richi`, `claude`, `cursor`, `codex`, or `antigravity`; pass
  `--chat ID` if the hook environment lacks `RICHI_CHAT_ID`):

```sh
richi scenario hook session-start --agent claude
richi scenario hook stop --agent claude --format claude
richi scenario hook pre-compact
```

  Pause (`scenario pause`), cancel (`scenario cancel`), or an open human gate
  (`waiting_human`) with no claimed steps stops further `Stop`-hook
  continuations immediately.
- **Importing shared scenarios.** Exported `.richi/scenarios/*.json` files
  contain the scenario `definition` and can carry prompts, shell commands,
  skills and memory writes. Inspect first with `--inspect` (read-only exit 0;
  an unpinned import of a trust-requiring scenario exits 1 with
  `code="trust_required"`) to review the computed `sha256` and
  `security_summary`, then pass the exact 64-character SHA-256 digest to bind
  trust to `(scope, project_id, sha256)`:

```sh
richi scenario import .richi/scenarios/review.json --project service-example --inspect
richi scenario import .richi/scenarios/review.json --project service-example --trust-sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
```

- **Storage.** Definitions live in workspace `metadata` and never appear in
  `recall` or `search`. Run state lives in `scenario_runs`, `scenario_steps`
  and `scenario_events` and is included in `richi backup`,
  `richi artifact backup` (including artifact versions referenced by
  `scenario_steps`) and `richi storage stats --deep`.

For complete agent procedures, see
[SCENARIOS.md](../skills/richi/references/SCENARIOS.md) and
[SCENARIOS_EVAL.md](../skills/richi/references/SCENARIOS_EVAL.md).
