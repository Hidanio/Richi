<p align="right">English | <a href="README.ru.md">Русский</a></p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
    <img alt="Richi — Engineering Decision Operating System (EDOS) for AI Agents" src="docs/assets/hero-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#see-it-in-action">Live UI</a> ·
  <a href="#architecture--two-independent-lifecycles">EDOS Architecture</a> ·
  <a href="#comparison-across-the-decision-lifecycle">Comparison</a> ·
  <a href="#measured-not-hyped">Benchmarks</a> ·
  <a href="#license">Free Individual License</a>
</p>

> **Agent memory asks *"what happened before?"* An Engineering Decision Operating System (EDOS) asks *"why did we decide this — and does it still hold?"***
>
> Richi decouples **swappable LLMs** and **task execution** from your **compounding engineering judgment**: engineering decisions, task-attached `decision_card` records, rejected dead ends, Git byte-level SHA-256 anchors, isolated standing `#rules`, immutable `/#storage` artifacts, and mechanically verified DAG workflows — in one local SQLite store (`Python 3.9+` stdlib, zero cloud) shared across **Claude Code**, **Codex**, **Cursor**, and **Antigravity**. Built for *mind engineering* — deliberate architectural design amplified by LLMs, not vibe coding.

**Installers 1.5.1 and 1.5.2**

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes
```

**1.6.0 and later** with automatic updates

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes --auto-update
```

On a new installation, this command schedules checks every six hours and installs compatible stable releases automatically. For manual updates, replace `--auto-update` with `--no-auto-update`. On 1.5.1 and 1.5.2 you can enable automatic updates after installation with `richi update auto enable --interval 6h --install`.

*Replace `claude` with `codex`, `cursor`, or `antigravity` (connect more clients anytime via `richi agents` or by rerunning with another `--agent`). Prefer a manual `pip` install? See [docs/INSTALLATION.md](docs/INSTALLATION.md). Next: run `richi init`, `richi project scan ~/code --apply`, and `richi map`.*

---

## Why an EDOS — Not Just Agent Memory

Models and chat sessions are disposable; **your engineering judgment should compound independently of any single LLM.** Memory is just one subsystem inside Richi — the primary object is a **verified engineering decision** backed by evidence, rejected alternatives, and a lifecycle that flags drift when code changes.

| Where Memory-Only Tools Break Down | How Richi (EDOS) Handles It |
|---|---|
| **Repeated dead ends:** your agent pitches the advisory-lock design you rejected 3 weeks ago | Decisions (`kind="decision"`), task `decision_card`s (`reconsider_when`), RCAs, and dead-end experiments stay linked with `supersedes` history. |
| **Silently rotting docs:** chat summaries and `CLAUDE.md` drift after every refactor | Claims bind to exact `(repo, path, commit SHA, Git blob, SHA-256)` bytes — `richi freshness status --check-git` flags real drift read-only. |
| **Context loss across tools:** switching from Cursor to Claude Code or Codex resets everything | **Model-agnostic local SQLite store** shared across Claude Code, Codex, Cursor, and Antigravity — with per-chat isolation so repos never bleed. |
| **Instruction hijacking:** retrieved notes or pasted PR snippets subtly alter agent behavior | **Hard trust wall**: standing `#rules` stay isolated from `recall`/`brief`/artifacts, and unverified LLM conclusions remain quarantined as `hypothesis`. |
| **Unverified AI reviews:** ad-hoc prompts skip checklists and overwrite last week's spec | **11 built-in DAG scenarios** (`9` delivery/review/research + `2` system maintenance) + **3 blocks** enforce human gates, 9 mechanical report checks (`findings_grounded`, `no_dirty_git`, etc.), and SHA-256 artifacts in `/#storage`. |

### The Decision Lifecycle in 60 Seconds

```sh
# 1. Before coding — collect active decisions, dead ends & task decision_card inline
richi --compact-json --project-path ~/code/atlas-billing brief "idempotency advisory lock" --project atlas-billing
# -> Returns entry:task:BILL-418 (decision_card with reconsider_when: "> 15k tx/s")
#    and entry:decision:outbox-idempotency-v2 anchored to src/idempotency.py @ 38eb2f1

# 2. Before merge — check which recorded decisions your branch diff actually touches
richi --project-path ~/code/atlas-billing sources impact --project atlas-billing --base main
# -> Maps changed files to Git-anchored decisions & specs (strictly read-only)

# 3. Two sprints later — catch byte-level code drift & stale hypotheses in one queue
richi --project-path ~/code/atlas-billing freshness status --project atlas-billing --check-git
# -> Flags exact commit/blob SHA-256 drift under `git_drift` (zero calendar noise)
```

## See It in Action

Run `richi map` to open the local `127.0.0.1` workbench (7 tabs + `/tracker`, `/board`, `/onboarding`). Everything below runs locally on a synthetic demo workspace (`Atlas Billing` and `Horizon Gateway`).

> [!NOTE]
> **Language support:** CLI search/stemming, docs, agent skills, `/board`, `/tracker`, and all stored engineering records support English and Russian; CLI help/messages are English, and the main `richi map` sidebar/tab chrome is currently in Russian (screenshots below display English `Atlas Billing` data).

### 1. Decision & Evidence Knowledge Graph (`/#map`)
Inspect active and superseded decisions, rejected experiments, RCAs, and project-scoped Encyclopedia terms — each linked to read-only Git commit snapshots.

<img alt="Richi Knowledge Graph showing Atlas Billing decisions, RCAs, dead-end experiments, and Git commit sources" src="docs/assets/ui-map.png" width="100%">

*Right panel: confirmed decision `Outbox + unique key` (`48 ms → 6.4 ms p99`), its reconsider trigger, and pinned Git commit actions (`Code`, `History`, `Diff`, `Check`).*

### 2. Visual DAG Scenarios & Multi-Agent Reviews (`/#scenarios`)
Run and customize **9 delivery/review/research workflows** (`feature-development`, `review`, `deep-review`, `bug-hunt`, `engineering-research`, `incident-triage`, etc.) alongside **2 system maintenance scenarios** (`knowledge-validation`, `workspace-hygiene`) with drag-and-wire steps, reusable Blocks, `storage` steps, and human approval gates. Unlike external workflow runners (LangGraph, n8n), Richi stays zero-daemon and never executes arbitrary shell code or spawns hidden agents — it governs step state, Git/report gates, and decision provenance for your existing coding agent.

<img alt="Richi Visual DAG Scenarios editor showing parallel reviewers, critics, and ADR verdict step" src="docs/assets/ui-scenarios.png" width="100%">

*Visual DAG canvas for `deep-review`: parallel independent reviewers and critics converging on an ADR verdict stored in `/#storage`, with typed step inputs on the right.*

### 3. Immutable Versioned Artifact Store (`/#storage`)
Preserve specs, ADRs, benchmarks, and audit dossiers as SHA-256 content-addressed bundles (adaptive `bzip2-9` compression) with `v1 → v2` diffs, `ra:` short URIs, and file-level `--uses` dependency lineage.

<img alt="Richi Artifact Store Explorer showing versioned Markdown spec v1 to v2 with SHA-256 verification" src="docs/assets/ui-storage.png" width="100%">

<details>
<summary><strong>4. Project Backlog &amp; Kanban Board (<code>/board</code>) — click to expand</strong></summary>

<br>

Capture thoughts (`tracker capture`), promote them into outcome-driven tasks, and coordinate Planned / In progress / Done work across agents with optimistic revisions and exclusive claim IDs.

<img alt="Richi Kanban Board showing Planned, In progress, and Done tasks across projects" src="docs/assets/ui-board.png" width="100%">

</details>

## Architecture & Two Independent Lifecycles

Richi separates **model intelligence** (swappable LLMs), **execution orchestration** (agents running tasks), and **accumulated engineering competence** (local decisions, evidence, rules, and verified scenarios) — running two independent loops over the same local store: **delivery** and **knowledge maintenance**.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg">
    <img alt="Richi EDOS Architecture: Swappable Agents, Per-Chat Isolation, Hard Trust Wall, Two Independent Lifecycles, 100% Local Engine" src="docs/assets/architecture-light.svg" width="100%">
  </picture>
</p>

<a id="what-richi-stores"></a>
<a id="что-сохраняет-richi"></a>
### What Ships in the Local Core Today

- **Decision Graph & Scoped Encyclopedia**: Engineering decisions (`kind="decision"`), structured `decision_card`s attached to tasks (`question`, `observations`, `recommendation`, `decision`, `reconsider_when` returned inline by `richi brief` and `entry get`), RCAs, confirmed dead-end experiments, cross-project dependencies, tools, and project-scoped term definitions.
- **Git Byte-Level Provenance**: `sources capture` records `(repo, path, commit SHA, Git blob, byte SHA-256)` — including read-only snapshots of uncommitted files — while `sources impact`, `sources git-check`, and `sources diff` inspect code drift without mutating branches.
- **Standing `#rules` & Safety Gates**: Global or per-project instructions isolated from `recall`/`brief` (audit-logged in `rule-log:`), automated branch-name checks (`richi rules check branch-name`), per-agent skill resolution, and SHA-256 trust pinning (`--trust-sha256`) on imported scenarios.
- **Visual DAG Scenarios & Composable Blocks**: **11 built-in scenarios** (`9` onboarding/delivery/review/research + `2` system maintenance) + **3 reusable blocks**, **12 step types** (including customizable `storage` steps), and **9 mechanical report checks** (such as `findings_grounded` verifying cited file paths/line ranges against the repository and `no_dirty_git` enforcing read-only reviews). Richi owns state and gates — never executes arbitrary shell commands or spawns hidden agents.
- **Immutable Artifact Store (`/#storage`)**: Content-addressed SHA-256 bundles, adaptive `bzip2-9` compression, workspace-local short URIs (`ra:<token>`), diffs, and `artifact verify` / `repack` / `backup` / `restore`.
- **Knowledge Maintenance & Hygiene**: Orthogonal `knowledge_state` (`hypothesis` quarantine / `confirmed` / `superseded`) vs. `work_state`, conditional TTL & Git-drift auditing (`richi freshness` — zero calendar noise on untouched code), structural graph hygiene checks (**Punisher**), token-confirmed cleanup of temp folders & stale Git worktrees (**Sanitizer**), and a built-in bilingual `engineering-writing` skill.

## Comparison Across the Decision Lifecycle

Compare how each category handles the **full lifecycle of an engineering decision** — not just past chat recall:

| Dimension | Static Markdown (`CLAUDE.md`) | Agent Memory (`Mem0`, `Graphiti`, `claude-mem`) | Task Trackers (`Beads`) | **Richi (EDOS)** |
|---|---|---|---|---|
| **Core unit of value** | Static repo prose | Past chat / session facts | Unblocked work-item queue | **Engineering decision + evidence lifecycle** |
| **Central question** | *"What static rules apply?"* | *"What happened before?"* | *"What task runs next?"* | ***"Why did we decide this — and does it still hold?"*** |
| **Drift & invalidation** | Manual edits; rots silently | Bi-temporal / recency chat graphs | Git-tracked issue status | **Git byte SHA-256 anchors** + `reconsider_when` + `freshness` queue |
| **Trust boundary** | None (all text = rules) | Memory mixed into context | Notes mixed into context | **Hard trust wall**: `#rules` isolated from data + `hypothesis` quarantine |
| **Lifecycles & artifacts** | Checklists & repo files | Memory layer only | Issue dependency tracker | **11 DAGs (9 delivery + 2 maintenance)**, 3 blocks, 9 checks, CAS `/#storage` |
| **Context footprint** | Root files loaded every turn | RAG chunks / session digests | Queryable ready queues | **Split guides (`−26%`)**, `--compact-json`, `discover`+`fetch`, `query` |
| **Local core & deps** | Local files, 0 deps | SaaS or DB / vector / LLM stack | Go binary + SQLite/Dolt/JSONL | **100% local SQLite**, `Python 3.9+` stdlib (`0` deps), **4 adapters** + 12 presets |
| **Best fit / Trade-off** | Zero setup, Git-diffable team docs | Managed cloud (`Mem0`/`Zep`) or passive hooks (`claude-mem`) | Git-native team issue sync | Free for solo (incl. commercial) work; paid only for shared team stores; macOS/Linux CLI-first |

## Measured, Not Hyped

An EDOS only compounds if agents locate prior decisions without burning context or hallucinating stale facts — every retrieval and token claim below links to its published eval report.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmarks-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmarks-light.svg">
    <img alt="Richi Verified Benchmarks: zero-word-overlap Hit@8 recall and o200k token reductions against strong baselines" src="docs/assets/benchmarks-light.svg" width="100%">
  </picture>
</p>

| Benchmark | Verified Result | Scope & Honest Caveat | Report |
|---|---|---|---|
| **Zero-word-overlap recall (1 call)** | **2.7% → 62.2%** Top-8 (`35.1%` zero-ML via `--also`) | 74 zero-word-overlap holdout queries on one private 297-card store; `62.2%` requires optional local `bge-m3` (`127.0.0.1`) + stored Qs. | [Report ↗](docs/SEMANTIC_RECALL_EVAL.md) |
| **Blind holdout agent efficiency** | **88.3%** accuracy (`98/111`), **−33%** searches, **−17%** tokens | 24 Claude Sonnet agents vs. multi-call hybrid `bge-m3` retry baseline (Stage 4); accuracy delta (`85.6% → 88.3%`) is not stat-sig (`p=0.55`). | [Report ↗](docs/SEMANTIC_RECALL_EVAL.md) |
| **Batch `discover` + `fetch`** | **−27.1%** `o200k` tokens, **−50%** calls (`4→2`), **−71.5%** latency | Synthetic fixture, oracle card selection, warm OS cache (`819 → 233 ms`). | [Report ↗](docs/RETRIEVAL_STORAGE_EVAL.md) |
| **Split per-operation guides** | **−26.1%** `o200k` / **−33.4%** `cl100k` workflow tokens | Identical 40 CLI calls, `12/12` validated; private 2-session, 1-model sample on top of already-trimmed `SKILL.md` (EN condensation helped `cl100k`). | [Report ↗](docs/COMPACT_OUTPUT.md) |
| **Native `query` vs. Python & dumps** | **−9.9% to −23.7%** vs. Python (**−94.3% to −98.7%** vs. raw dumps) | Op-only visible tokens on 80 synthetic cards (`0%` on known-ref lookup); cold bound chats pay a one-time guide load. | [Report ↗](docs/AGENT_WORKFLOW_EVAL.md) |
| **Compact JSON stdout** | **−21.8%** `o200k` / **−19.6%** `cl100k` across 7 recall calls | Synthetic 5-card corpus under generous output-char budget, `0` invariant violations; `tiktoken` text proxy. | [Report ↗](docs/COMPACT_OUTPUT.md) |
| **Local CLI & recall latency** | **22–39 ms** in-process `recall` (10k); **261.5–287.8 ms** release CLI median | macOS arm64, Python 3.9.6, SQLite 3.43.2, warm cache (in-process via instrumented `cProfile`; `dev` CLI median `275.7–304.5 ms`; not an SLA). | [Report ↗](docs/CLI_STARTUP.md) |

<a id="быстрый-старт"></a>
## Quick Start

**Requirements**: macOS or Linux, **Python 3.9+**, `git` (for Git provenance). Zero third-party Python dependencies.

```sh
# 1. Install Richi with automatic updates and connect your primary AI agent.
# With installer 1.5.1 or 1.5.2, omit --auto-update and see the update options below.
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes --auto-update

# 2. Initialize the local store and register your repositories
richi init
richi project scan ~/code --apply

# 3. Launch the local web workbench (Graph, Scenarios, /#storage, /board, /onboarding)
richi map
```

On releases with [checkpoint hooks](docs/SETUP.md#checkpoint-hooks), new Claude Code, Codex, Cursor and Antigravity connections use `remind`. A hint goes to the agent without an extra model call. The agent decides what to save in the task journal. To skip these hooks, add `--checkpoint-hooks off` before `--yes` in the installer command.

Run `richi agents --status` to see each agent’s mode or `richi agents` to change it. Check the permissions in the selected client before starting a new chat. In Codex, review and approve Richi’s commands in `/hooks` or Settings → Hooks.

[Compare modes and hand off a task without repeating a failed experiment](docs/CHECKPOINT_HOOKS.md). For other clients, see [how to send chat events to Richi](skills/richi/references/CHECKPOINTS.md#other-clients).

Start a new chat with your agent and ask it to run the built-in **`onboarding`** scenario (or open `/onboarding` from `richi map`) for a 3-minute guided tour of EDOS on your own store. To connect additional agents (`codex`, `cursor`, `antigravity`), run `richi agents` or rerun the installer with `--agent <name>`.

<details>
<summary><strong>Updates, rollback, dev mode, and offline install</strong></summary>

```sh
# Check config, active runtime and scheduled updates
richi config show
richi update auto status

# Update to latest release or roll back safely (never deletes memory)
richi update apply
richi update rollback

# Upgrade SQLite schema forward-only (automatic backup first)
richi migrate

# Run from a local Git checkout (dev mode)
richi config set development.source /path/to/Richi
richi config set dev true
richi config set dev false
```

Rerunning the installer preserves your update settings. To enable automatic updates on an existing installation, run `richi update auto enable --interval 6h --install`. To stop all background update checks, run `richi update auto disable`. A manual rollback pauses automatic installation.

See [docs/INSTALLATION.md](docs/INSTALLATION.md) (manual `pip` install), [docs/SETUP.md](docs/SETUP.md) (offline install & agent integrations), [docs/UPDATES.md](docs/UPDATES.md), and [docs/MIGRATION.md](docs/MIGRATION.md).

</details>

<a id="workspaces"></a>
<a id="рабочие-области"></a>
## Workspaces & Multi-Agent Isolation

Keep personal experiments, employer repos, and client projects in completely separate SQLite stores while sharing the same Richi CLI across all four built-in clients:

```sh
richi workspace create work
richi use work
richi init
richi project add ~/code/atlas-billing --id atlas-billing
```

- **Per-chat workspace binding**: Each agent conversation binds explicitly to one workspace (`richi chat bind work` or `richi chat bind --current`). Switching the global CLI workspace (`richi use`) never redirects an already-bound chat.
- **Repository guard**: `richi project check /path/to/repo --id atlas-billing` and `--project-path` verify repository membership before memory operations so worktrees and nested clones never write to the wrong project.

Full details in [docs/WORKSPACES.md](docs/WORKSPACES.md).

<a id="agent-setup-and-workflow"></a>
<a id="настройка-и-работа-агента"></a>
## Documentation Hub

All guides are maintained in **English** and **Russian** (`*.md` / `*.ru.md`) and validated automatically in CI.

| Area | Guides |
|---|---|
| **Setup & CLI** | [Installation](docs/INSTALLATION.md) · [Agent Setup & Offline Install](docs/SETUP.md) · [CLI Reference](docs/CLI.md) · [Workspaces](docs/WORKSPACES.md) · [Updates](docs/UPDATES.md) · [Migration](docs/MIGRATION.md) |
| **Task checkpoints** | [Choose a hook mode and hand off a task](docs/CHECKPOINT_HOOKS.md) · [Checkpoint commands](skills/richi/references/CHECKPOINTS.md) |
| **Workflows & Storage** | [Scenarios & Visual DAGs](docs/SCENARIOS.md) · [Artifact Store & SQLite Storage](docs/STORAGE.md) · [Tools Catalog](docs/TOOLS.md) · [Agent Skill (`SKILL.md`)](skills/richi/SKILL.md) |
| **Benchmarks & Evals** | [Semantic Recall Eval](docs/SEMANTIC_RECALL_EVAL.md) · [Compact Output Eval](docs/COMPACT_OUTPUT.md) · [Agent Workflow Eval](docs/AGENT_WORKFLOW_EVAL.md) · [Retrieval & Storage Eval](docs/RETRIEVAL_STORAGE_EVAL.md) · [CLI Startup](docs/CLI_STARTUP.md) |
| **Development** | [Testing Guide](docs/TESTING.md) · [Releasing](docs/RELEASING.md) · [Evaluation Harness](evals/README.md) |

## Frequently Asked Questions

<details>
<summary><strong>How is an EDOS different from agent memory tools like Mem0, Graphiti, or claude-mem?</strong></summary>

Memory tools focus on storing and retrieving past chat observations. In Richi, memory is only one layer: the primary object is an **engineering decision** linked to Git byte anchors, immutable versioned artifacts (`/#storage`), rejected dead ends, `reconsider_when` triggers, isolated standing `#rules`, and mechanically checked DAG workflows (including 2 dedicated maintenance scenarios that audit drift, hypotheses, graph curation, and workspace hygiene).

</details>

<details>
<summary><strong>Why not just use <code>CLAUDE.md</code> or <code>AGENTS.md</code>?</strong></summary>

Static Markdown loads root files on every turn (even nested or glob rules stay static prose), silently rots as code changes, and mixes standing instructions with project notes. Richi keeps `#rules` isolated from searchable evidence, verifies claims against exact Git commit/blob SHA-256 anchors, and runs checked DAG scenarios.

</details>

<details>
<summary><strong>Does Richi run a background daemon or mutate my Git repo?</strong></summary>

No. There is no always-on daemon and no background repository scanning. The quick start uses the OS scheduler for updates on new installations. Disk checks require separate opt-in. The CLI runs on demand, and `richi map` runs a local loopback server until `richi map stop`. Richi inspects Git strictly read-only and owns scenario state/gates without executing arbitrary shell commands or spawning hidden agents.

</details>

<details>
<summary><strong>Is any of my code or knowledge sent to a cloud?</strong></summary>

No. SQLite data, Git snapshots, and SHA-256 artifacts stay 100% local on your machine. Optional semantic search only connects to loopback (`127.0.0.1`) embedding servers.

</details>

<details>
<summary><strong>Does it bloat my agent's context window?</strong></summary>

No. Richi uses split per-operation guides (`−26.1%` `o200k` / `−33.4%` `cl100k` workflow tokens), `--compact-json` (`−21.8%` stdout tokens), batch `discover` + `fetch` (`−27.1%` tokens, `−50%` calls), bounded outputs (`--max-chars`), and native `query` aggregations.

</details>

<details>
<summary><strong>What's the license catch?</strong></summary>

Individual developers use Richi free on personal or employer laptops — including commercial work and cloud AI agents working on your personal store. A paid license is only needed for shared team stores, centralized IT rollout, team CI/bots/APIs, or commercial hosting/bundling.

</details>

<a id="лицензия"></a>
## License

Richi is distributed under the **Richi Source-Available License 3.0** (see [LICENSE.md](LICENSE.md) and the plain-language summary in [LICENSING.md](LICENSING.md)).

- **Free for Individual Use**: Personal or employer devices, commercial software development, consulting, and cloud AI agents working on your personal store.
- **Commercial License Required**: Shared stores across multiple users, centralized IT deployment or policy-enforced rollout, team CI/bots/APIs/MCP bridges, or commercial hosting/bundling.

Copyright © 2026 Richardas Kuchinskas.

<a id="участие"></a>
## Contributing

Bug reports, ideas, and pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR (code contributions require agreement to the contributor terms in that file).

<a id="author-and-contact"></a>
<a id="автор-и-контакт"></a>
## Author & Contact

**Richardas Kuchinskas** — [Telegram `@hidanio`](https://t.me/hidanio) · [LinkedIn](https://linkedin.com/in/hidanio/)
