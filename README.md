<p align="right">English | <a href="README.ru.md">Русский</a></p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg">
    <img alt="Richi — Git-Verified Project Memory and Workflows for AI Coding Agents" src="docs/assets/hero-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#see-it-in-action">Live UI</a> ·
  <a href="#how-richi-compares">Comparison</a> ·
  <a href="#measured-not-hyped">Benchmarks</a> ·
  <a href="docs/CLI.md">CLI Reference</a> ·
  <a href="#license">Free for individual (incl. commercial) work</a>
</p>

> **Stop re-explaining your codebase after every chat reset — or watching `CLAUDE.md` rot.**
> Richi is a **100% local SQLite memory and workflow layer** shared across **Claude Code**, **Codex**, **Cursor**, and **Antigravity**. It anchors architectural decisions and rejected dead ends to exact Git file bytes, isolates human `#rules` from untrusted recall, and runs verified DAG reviews with **zero runtime dependencies** (`Python 3.9+` stdlib only).

```sh
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes
```

*Replace `claude` with `codex`, `cursor`, or `antigravity` (wire additional agents anytime via `richi agents` or by rerunning with another `--agent`). Prefer a manual `pip` install? See [docs/INSTALLATION.md](docs/INSTALLATION.md). Next: run `richi init`, `richi project scan ~/code --apply`, and `richi map`.*

---

## Why Engineers Switch to Richi

| The Moment You Switch | What Changes with Richi |
|---|---|
| **Your agent just pitched the exact advisory-lock design you rejected 3 weeks ago** | Decisions, RCAs, and dead-end experiments stay linked in a local graph with explicit *"reconsider when"* triggers and `supersedes` history. |
| **Your `CLAUDE.md` still documents auth middleware you deleted two sprints ago** | Claims bind to exact `(repo, path, commit SHA, Git blob, SHA-256)` bytes — `richi sources git-check` detects real code drift read-only. |
| **You debugged in Cursor, switched to Claude Code — and started from zero** | **One local SQLite workspace** serves Claude Code, Codex, Cursor, and Antigravity, with per-chat isolation so work and personal repos never bleed. |
| **A pasted PR comment or doc snippet quietly hijacked your agent's behavior** | **Hard trust boundary**: human-authored `#rules` are strictly isolated from memory, sources, and artifacts — retrieved recall is always untrusted evidence, never instructions. |
| **Your "deep review" prompt skipped half the checklist and overwrote last week's spec** | **14 built-in DAG scenarios + 4 reusable blocks** enforce human approval gates, 8 mechanical report checks, and SHA-256 versioned artifacts (`v1 → v2` diffs). |

### What It Looks Like in Practice (60 Seconds)

```sh
# 1. Before touching billing retries, your agent checks past decisions & dead ends
richi --compact-json --project-path ~/code/atlas-billing recall "idempotency advisory lock"
# -> Returns decision:outbox-idempotency-v2 (supersedes PG advisory locks: 48 ms -> 6.4 ms p99),
#    anchored to atlas-billing:src/idempotency.py @ HEAD, reconsider_when: "> 15k tx/s"

# 2. Two sprints later, someone refactors idempotency.py — Richi flags the stale claim read-only
richi --project-path ~/code/atlas-billing sources git-check --project atlas-billing
# -> Reports exact blob/byte drift against HEAD without touching branches or working tree
```

---

## See It in Action

Run `richi map` to open the local `127.0.0.1` workbench (7 tabs + `/tracker`, `/board`, `/onboarding`). Everything below runs locally on a synthetic demo workspace (`Atlas Billing` and `Horizon Gateway`).

> *Language note: the CLI, docs, agent skills, and `/board` / `/tracker` views support English and Russian; the main `richi map` workbench UI chrome is currently in Russian.*

### 1. Interactive Knowledge Graph & Git Provenance (`/#map`)
Explore linked projects, decisions, dead-end experiments, RCAs, and scoped Encyclopedia terms — each backed by read-only Git snapshots.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ui-map-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ui-map-light.png">
  <img alt="Richi Knowledge Graph showing Atlas Billing decisions, RCAs, experiments, and Git commit sources" src="docs/assets/ui-map-light.png" width="100%">
</picture>

### 2. Visual DAG Scenarios & Multi-Agent Reviews (`/#scenarios`)
Build, edit, and run repeatable pipelines (`feature-development`, `deep-review`, `bug-hunt`, `incident-triage`, plus 3 self-maintenance system scenarios) with drag-and-wire steps, reusable Blocks, `storage` steps, and human gates.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ui-scenarios-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ui-scenarios-light.png">
  <img alt="Richi Visual DAG Scenarios editor showing parallel reviewers, critics, and ADR verdict step" src="docs/assets/ui-scenarios-light.png" width="100%">
</picture>

### 3. Immutable Versioned Artifact Store (`/#storage`)
Keep specs, ADRs, k6 benchmarks, and review dossiers as SHA-256 content-addressed bundles (adaptive `bzip2-9` compression) with `v1 → v2` diffs, `ra:` short URIs, and file-level `--uses` lineage.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ui-storage-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ui-storage-light.png">
  <img alt="Richi Artifact Store Explorer showing versioned Markdown spec v1 to v2 with SHA-256 verification" src="docs/assets/ui-storage-light.png" width="100%">
</picture>

<details>
<summary><strong>4. Project Backlog &amp; Kanban Board (<code>/board</code>) — click to expand</strong></summary>

<br>

Capture thoughts (`tracker capture`), promote them into outcome-driven backlog tasks, and coordinate Planned / In progress / Done columns with optimistic revisions and exclusive claim IDs.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ui-board-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ui-board-light.png">
  <img alt="Richi Kanban Board showing Planned, In progress, and Done tasks across projects" src="docs/assets/ui-board-light.png" width="100%">
</picture>

</details>

---

## Architecture & Trust Boundary

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg">
    <img alt="Richi Local Architecture: 4 agent clients, per-chat workspace isolation, trust wall between #rules and evidence, local SQLite engine" src="docs/assets/architecture-light.svg" width="100%">
  </picture>
</p>

<a id="что-сохраняет-richi"></a>
### What Richi Stores & Orchestrates

- **Knowledge Graph & Scoped Encyclopedia**: Tasks, decisions, RCAs, dead-end experiments, cross-project dependencies, tools, and project-scoped definitions (so the same term means different things in different repos without collision).
- **Git Byte-Level Provenance**: `sources capture` records `(repo, path, commit SHA, Git blob, byte SHA-256)`; `sources git-check` and `sources diff` verify claims read-only against `HEAD` or your working tree without mutating branches.
- **Standing `#rules` & Safety Gates**: Global or per-project instructions with automated branch-name validation (`richi rules check branch-name`), per-agent skill resolution, and SHA-256 trust pinning (`--trust-sha256`) on imported scenarios.
- **Visual DAG Scenarios & Composable Blocks**: **14 built-in scenarios** (5 categories: Onboarding, Development, Review, Research, System Maintenance) + **4 reusable blocks**, **12 step types** (including customizable `storage` steps), and **8 mechanical report checks**. Richi owns state and gates — never executes arbitrary shell commands or spawns hidden agents.
- **Immutable Artifact Store (`/#storage`)**: Content-addressed SHA-256 bundles, adaptive `bzip2-9` compression, workspace-local short URIs (`ra:<token>`), diffs, and `artifact verify` / `repack` / `backup` / `restore`.
- **Freshness & Hygiene Engine**: Conditional TTL & Git-drift audit (**Punisher**), tracked temporary file & Git worktree cleanup (**Sanitizer**), and a built-in bilingual `engineering-writing` skill.

---

## How Richi Compares

| Dimension | `CLAUDE.md` / `AGENTS.md` | Cloud / Graph APIs (`Mem0`, `Zep / Graphiti`, `Supermemory`) | `Beads` | `claude-mem` | **Richi** |
|---|---|---|---|---|---|
| **Storage & deps** | Local Markdown, 0 deps | SaaS or local vector/graph DB + LLM stack | Single Go binary, SQLite + Git JSONL | Node + SQLite FTS5 + vector DB | **100% local SQLite**, `Python 3.9+` stdlib (`0` deps) |
| **Drift detection** | Manual edits; rots silently | Bi-temporal / recency graphs (not Git-byte verified) | Git-tracked issue state | Passive session timestamps | **Git byte-level SHA-256 anchors** + drift queue |
| **Trust boundary** | None (all text = rules) | Retrieved memory mixed into context | Issue notes mixed into context | Transcripts mixed into context | **Hard trust wall**: `#rules` isolated from evidence |
| **Context footprint** | Loaded in full every turn | RAG chunks injected per turn | Queryable ready queues | Progressive disclosure digests | **Split guides (`−26%`)**, `--compact-json`, native `query` |
| **Workflows & artifacts** | Prose checklists & repo files | Memory layer only | Dependency issue tracker | Passive hook journal | **14 DAG scenarios + 4 blocks**, 8 checks, CAS `/#storage` |
| **Agent portability** | Fragmented per-tool files | API / SDK per client | CLI across multiple agents | Hook-driven (primarily Claude/MCP) | **4 built-in adapters** + 12 skill-folder presets + per-chat isolation |
| **Best fit / Trade-off** | Zero setup, Git-diffable team docs | Managed multi-user cloud scale & hosted ingestion | Git-native team issue tracking | Zero-effort passive session capture | Free for individual (incl. commercial) work; team sharing is paid; macOS/Linux CLI-first |

---

## Measured, Not Hyped

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmarks-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmarks-light.svg">
    <img alt="Richi Verified Benchmarks: zero-word-overlap Hit@8 recall and o200k token reductions against strong baselines" src="docs/assets/benchmarks-light.svg" width="100%">
  </picture>
</p>

| Benchmark | Verified Result | Scope & Honest Caveat | Report |
|---|---|---|---|
| **Zero-word-overlap recall (1 call)** | **2.7% → 62.2%** Top-8 (`35.1%` with zero ML via `--also`) | 74 zero-word-overlap holdout queries on one private 297-card store; `62.2%` requires optional local `bge-m3` (`127.0.0.1`) + stored Qs. | [SEMANTIC_RECALL_EVAL.md](docs/SEMANTIC_RECALL_EVAL.md) |
| **Blind holdout agent efficiency** | **88.3%** accuracy (`98/111`), **−33%** searches, **−17%** tokens | 24 Claude Sonnet agents vs. Stage 4 multi-call retry; accuracy delta (`85.6% → 88.3%`) is not stat-sig (`p=0.55`). | [SEMANTIC_RECALL_EVAL.md](docs/SEMANTIC_RECALL_EVAL.md) |
| **Batch `discover` + `fetch`** | **−27.1%** `o200k` tokens, **−50%** calls (`4→2`), **−71.5%** latency | Synthetic fixture, oracle card selection, warm OS cache (`819 → 233 ms`). | [RETRIEVAL_STORAGE_EVAL.md](docs/RETRIEVAL_STORAGE_EVAL.md) |
| **Split per-operation guides** | **−26.1%** `o200k` / **−33.4%** `cl100k` workflow tokens | Identical 40 CLI calls, `12/12` validated; private 2-session, 1-model sample on top of already-trimmed `SKILL.md` (EN condensation helped `cl100k`). | [COMPACT_OUTPUT.md](docs/COMPACT_OUTPUT.md) |
| **Native `query` vs. Python & dumps** | **−9.9% to −23.7%** vs. Python (**−94.3% to −98.7%** vs. raw dumps) | Op-only visible tokens on 80 synthetic cards (`0%` on known-ref lookup); cold bound chats pay a one-time guide load. | [AGENT_WORKFLOW_EVAL.md](docs/AGENT_WORKFLOW_EVAL.md) |
| **Compact JSON stdout** | **−21.8%** `o200k` / **−19.6%** `cl100k` across 7 recall calls | Synthetic 5-card corpus with ample budget, `0` invariant violations; `tiktoken` text proxy. | [COMPACT_OUTPUT.md](docs/COMPACT_OUTPUT.md) |
| **Local CLI & recall latency** | **22–39 ms** in-process `recall` (10k); **261.5–287.8 ms** release CLI median | macOS arm64, Python 3.9.6, SQLite 3.43.2, warm cache (in-process is single `cProfile` call; `dev` CLI median `275.7–304.5 ms`; not an SLA). | [CLI_STARTUP.md](docs/CLI_STARTUP.md) |

---

<a id="быстрый-старт"></a>
## Quick Start

**Requirements**: macOS or Linux, **Python 3.9+**, `git` (for Git provenance). Zero third-party Python dependencies.

```sh
# 1. Install Richi and connect your primary AI agent
curl -fsSL --proto '=https' --proto-redir '=https' https://github.com/Hidanio/Richi/releases/latest/download/install.sh | sh -s -- --agent claude --yes

# 2. Initialize the local store and register your repositories
richi init
richi project scan ~/code --apply

# 3. Launch the local web UI (Graph, Scenarios, /#storage, /board, /onboarding)
richi map
```

Start a new chat with your agent and ask it to run the built-in **`onboarding`** scenario (or open `/onboarding` from `richi map`) for a 3-minute guided tour of your own store. To connect additional agents (`codex`, `cursor`, `antigravity`), run `richi agents` or rerun the installer with `--agent <name>`.

<details>
<summary><strong>Updates, rollback, dev mode, and offline install</strong></summary>

```sh
# Check config and active runtime
richi config show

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

See [docs/INSTALLATION.md](docs/INSTALLATION.md) (manual `pip` install), [docs/SETUP.md](docs/SETUP.md) (offline install & agent integrations), [docs/UPDATES.md](docs/UPDATES.md), and [docs/MIGRATION.md](docs/MIGRATION.md).

</details>

---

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

---

<a id="настройка-и-работа-агента"></a>
## Documentation Hub

All guides are maintained in **English** and **Russian** (`*.md` / `*.ru.md`) and validated automatically in CI.

| Area | Guides |
|---|---|
| **Setup & CLI** | [Installation](docs/INSTALLATION.md) · [Agent Setup & Offline Install](docs/SETUP.md) · [CLI Reference](docs/CLI.md) · [Workspaces](docs/WORKSPACES.md) · [Updates](docs/UPDATES.md) · [Migration](docs/MIGRATION.md) |
| **Workflows & Storage** | [Scenarios & Visual DAGs](docs/SCENARIOS.md) · [Artifact Store & SQLite Storage](docs/STORAGE.md) · [Tools Catalog](docs/TOOLS.md) · [Agent Skill (`SKILL.md`)](skills/richi/SKILL.md) |
| **Benchmarks & Evals** | [Semantic Recall Eval](docs/SEMANTIC_RECALL_EVAL.md) · [Compact Output Eval](docs/COMPACT_OUTPUT.md) · [Agent Workflow Eval](docs/AGENT_WORKFLOW_EVAL.md) · [Retrieval & Storage Eval](docs/RETRIEVAL_STORAGE_EVAL.md) · [CLI Startup](docs/CLI_STARTUP.md) |
| **Development** | [Testing Guide](docs/TESTING.md) · [Releasing](docs/RELEASING.md) · [Evaluation Harness](evals/README.md) |

---

## Frequently Asked Questions

<details>
<summary><strong>Why not just use <code>CLAUDE.md</code> or <code>AGENTS.md</code>?</strong></summary>

Static Markdown loads in full on every turn, silently rots as code changes, and mixes standing instructions with project notes. Richi keeps `#rules` isolated from searchable evidence, verifies claims against exact Git commit/blob SHA-256 anchors, and runs checked DAG scenarios.

</details>

<details>
<summary><strong>Is any of my code or memory sent to a cloud?</strong></summary>

No. SQLite data, Git snapshots, and SHA-256 artifacts stay 100% local on your machine. Richi never reads repositories or chats in the background, and optional semantic search only connects to loopback (`127.0.0.1`) embedding servers.

</details>

<details>
<summary><strong>Does it bloat my agent's context window?</strong></summary>

No. Richi uses split per-operation guides (`−26.1%` `o200k` / `−33.4%` `cl100k` workflow tokens), `--compact-json` (`−21.8%` stdout tokens), batch `discover` + `fetch` (`−27.1%` tokens, `−50%` calls), bounded outputs (`--max-chars`), and native `query` aggregations.

</details>

<details>
<summary><strong>Will it break if I switch between Claude Code, Codex, Cursor, and Antigravity?</strong></summary>

No. All four built-in clients (plus 12 skill-folder presets) share the same workspace SQLite store, artifacts, backlog, and scenarios, and standing rules resolve per-agent skill names automatically.

</details>

<details>
<summary><strong>What's the license catch?</strong></summary>

Individual developers use Richi free on personal or employer laptops — including commercial work and cloud AI agents working on your personal store. A paid license is only needed for shared team stores, centralized IT rollout, team CI/bots/APIs, or commercial hosting/bundling.

</details>

---

<a id="лицензия"></a>
## License

Richi is distributed under the **Richi Source-Available License 3.0** (see [LICENSE.md](LICENSE.md) and the plain-language summary in [LICENSING.md](LICENSING.md)).

- **Free for Individual Use**: Personal or employer devices, commercial software development, consulting, and cloud AI agents working on your personal store.
- **Commercial License Required**: Shared stores across multiple users, centralized IT deployment or policy-enforced rollout, team CI/bots/APIs/MCP bridges, or commercial hosting/bundling.

Copyright © 2026 Richardas Kuchinskas.

---

<a id="участие"></a>
## Contributing

Bug reports, ideas, and pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR (code contributions require agreement to the contributor terms in that file).

---

<a id="автор-и-контакт"></a>
## Author & Contact

**Richardas Kuchinskas** — [Telegram `@hidanio`](https://t.me/hidanio) · [LinkedIn](https://www.linkedin.com/in/richardas-kuchinskas/)
