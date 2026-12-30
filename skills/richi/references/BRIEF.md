<a id="контекст-инженерной-задачи"></a>

# Engineering task context

English | [Русский](BRIEF.ru.md)

`brief` assembles one bounded JSON response from a query, an optional selected
code change and stored relationships. This is an explicit read of shared memory.

```sh
richi brief 'почему выбрали этот timeout' \
  --project service-example --limit 8 --max-chars 16000

richi brief "cache eviction under overload" --project service-example --for-planning

richi brief 'ABC-123: изменение timeout' \
  --project service-example --base BASE_COMMIT --target HEAD

richi brief 'проверка текущих изменений' \
  --project service-example --base HEAD --worktree

richi brief 'применим ли прежний опыт работы с кешем' \
  --project service-example --check-sources --target HEAD

richi brief 'какой опыт учесть перед изменением кеша' \
  --check-sources --check-limit 12
```

`--base` enables Git selection and requires `--project`, the ID of a registered
repository. `--check-sources` independently enables checks of stored files
for selected cards. Without either flag, Git is not invoked; ordinary brief retains
its previous behavior.

`--target`, `--worktree` and `--repo` are allowed with `--base` or `--check-sources`.
Without `--base`, explicitly supplying any of these parameters requires `--project`.
`--target` and `--worktree` are mutually exclusive. `--repo` selects a linked worktree
of the registered repository according to [GIT.md](GIT.md).
Exact endpoints are compared; there is no automatic merge-base. Working-tree diff
selection follows the restrictions in [IMPACT.md](IMPACT.md), including
rejection of external clean/process filters. SQLite is read in one transaction;
the Git working copy remains mutable during the read.

<a id="как-подготовить-план"></a>

## Planning a change

If the task ID is unknown, search for a condition, a measurement or the reason
an approach failed. The matching current checkpoint comes first in the preview.
For a known task, first look up the exact task ID or issue key in its
project. The task's `checkpoints` preview can show up to three current topics
with their reasons. Follow `checkpoints.read_more` to read the full evidence
and [check conditions before a retry](CHECKPOINTS.md). A tight budget can
leave only a pointer. Check `checkpoint_read_more` if the task itself did not fit.

Use `--for-planning` to find ideas for tests. Read `results` first.
The `planning_leads` list can hold one link
even when `no_match` is true. It points to a confirmed record that fell below
the query coverage threshold. It cannot seed the graph, displace evidence
or count toward the answer. Only records in the requested project qualify when
you pass `--project` or, in its absence, `--project-path`.

Compare `matched_terms` and `unmatched_terms`. Follow `read_more` and check the
scope, measurements and sources against the target before drawing a conclusion.
The usual freshness rules apply. Even a fresh lead needs this check.
`--check-sources` checks the main results only. For example, an eviction test
on a single worker can suggest replaying the same input with two workers.
State what would differ between a shared limit and a per-worker limit.

Richi skips this search for exact lookups, routed issue keys and recognized
file or URI lookups.
Richi first looks for a task, investigation or experiment with a repeated topic
or two matching terms in the title or summary. If none qualifies and `no_match`
is true, Richi also considers notes, facts, procedures and decisions. These need
two distinct query terms in the title or summary. A name such as `Parser::decode`
counts once, even if `matched_terms` lists its parts. Tags alone never qualify.
Leads use remaining space after the source checks.
`planning_leads_omitted` counts pointers left out by the limit or budget when
the counter fits. The planning fields may be absent. Increase `--max-chars`
if direct evidence exhausted the budget.

<a id="откуда-берутся-карточки"></a>

## Where cards come from

1. The query uses existing `recall`: the same lexical rules, exact Jira ID
   protection, handling of ambiguous concepts and one hop along an explicit relationship.
   `brief` also matches words in the current decision question, observations, recommendation,
   outcome and reconsideration criteria, and in a measurement’s metric, value, unit and sample.
   These matches enter the same ranking and carry `decision_card` or `measurement`
   in `query_match_reasons`. Supplying a project raises the relevance of its records.
2. The specified diff uses `sources impact`. Matches are determined by sources
   for changed files, including supported legacy `git:FULL_SHA[:path]` links.
3. The first three direct entry/entity matches from the diff are checked for one hop
   along explicit sourced relationships. Relationship cards with `edge:` refs do not become
   traversal nodes. Project membership does not expand into all its records. Neighbors
   found only through the graph do not initiate another hop.

Run `richi search-index build` to index word prefixes in existing decision cards and measurements.
`brief` searches new or edited annotations directly until the next build. It also searches them
directly when the workspace has no index or uses one built by an older release.

The query and diff channels are independent: for example, an experiment without a Jira ID
may enter through a stored relationship with a task found by diff files. This does not weaken
the Jira filter of ordinary recall. Relationship type and direction remain visible; a hop
does not prove causal impact or applicability of past experience to new code.

By default, both channels and relationships use only `confirmed`. For historical
or unresolved material, explicitly add `--include-superseded` or
`--include-hypotheses`. These states are preserved in the response. `work_state` is also
passed through without promotion: merged does not mean released.

<a id="как-читать-результат"></a>

## Reading the result

`sources_scope: "record"` identifies general references for the record.
For a number, cite the `source` inside its `measurements` row. Each row keeps
the metric, value, unit and sample together with that calculation, even if it
comes from the last source on a long task. Up to eight observations are
selected by overlap with the question, with ties in recorded order.
Use the unit's recorded spelling when searching for measurements such as `5 MW`
or `5 mW`. In a question such as “Was it 5 MW?”, the number and symbol are matched
together. Each endpoint keeps its written unit. In `5 min → 1 s`, searches for
`5min` and `1s` find their respective endpoints. A bare value such as `12` can
take the row’s declared unit. Words describing the sample remain searchable by prefix, so `cana`
can find “50 canary requests”. A query for `200ms` can also find a metric such as “RPCs completed
within 200 ms”. Read the metric and unit together to distinguish a deadline from the reported count.
`measurements_omitted` counts whole observations omitted by selection or
budget. Use `read_more` for the complete record. On older records without
these annotations, verify numbers against the original calculation.
Compact source headers in recall, record reads and graph connections keep the
citation and a per-source `measurements_omitted` count. The full record includes
every observation for that citation.

- `results` are deduplicated by stable `ref`. `selected_by` shows `query`,
  `code_change` or `explicit_relation`; additional reasons appear in
  `query_match_reasons` and `code_match_reasons`.
- `matches` contains the exact index in the original sources array, SHA and matching
  paths. `connections` preserves the edge ref, direction, description, sources and
  `anchor_ref`. A related result is retained together with at least one
  card from which it was obtained; the full edge has a separate `read_more`.
- `summary_excerpt` contains verbatim excerpts. Read `is_excerpt` and omission
  counters. Open the full card through `read_more` before drawing a conclusion
  or applying a procedure. Truncated responses must not be written back.
- `comparison` records the full SHAs of selected diff endpoints.
  Selection itself does not compare each source's bytes with the target. For that check,
  add `--check-sources` or use
  `sources git-check --ref REF --source N` for a specific piece of evidence.
- A task's `decision_card` shows its question, sourced observations, attributed
  recommendation, recorded decision and review condition. `pending` means the
  question is open. An accepted or rejected decision includes the decision
  maker and evidence. Follow the references for context. Cards are maintained
  explicitly, and older tasks may have none. If the complete card exceeds the
  brief budget, `decision_card_omitted` and `read_more` point to the full task.
  See [ENTRY_WRITE.md](ENTRY_WRITE.md).
- `coverage` separates search completeness, diff-source inspection and the limit
  on related candidates. `coverage_complete` refers to these bounded
  mechanisms, not completeness of all system knowledge or dependencies.

Exact query matches are protected first, then query and file channels alternate.
Up to two slots may go to related cards; they do not displace
exact IDs. Ranks from different mechanisms are not added together. Without a diff,
ordinary recall selection is preserved until the shared budget is applied.

The result limit is 1–50, and the budget is 4000–100000 characters for the entire JSON,
including the final newline. Defaults are 8 cards and 16000 characters. Excerpts
and secondary evidence are shortened first, then whole cards and relationships
left without their anchor card are removed. Full refs, SHAs and sources are not truncated.
An unusually large mandatory response header may require a larger budget.

`candidate_count` is the number of unique cards reaching assembly; candidates
outside internal shortlists are separately reflected in `coverage`. `selection_omitted`
shows omissions caused by the card limit; `budget.omitted_results` shows subsequent
reductions due to size. `no_match` becomes true only when there are no
matches and all declared coverage is complete. An empty response with omissions does not mean
that relevant experience does not exist.

<a id="проверка-источников-выбранных-карточек"></a>

## Checking sources of selected cards

`--check-sources` compares stored Git-source bytes with the selected target.
First, ordinary brief selects cards and fits context into the budget; then
checking reads the full `sources` arrays of only those cards. Source truncation
in an excerpt does not change their indices or restrict checking to that excerpt.
Other nodes and relationship sources shown only inside `connections`
do not become an additional set of checks.

`--check-limit` specifies the number of Git-check attempts: the default is 12, and the allowed range is
1–50. It can be explicitly supplied only with `--check-sources`. An unavailable repository
or invalid anchor consumes an attempt; ordinary URLs, commit-only links
without a path and sources outside the selected repository do not. This is a bounded
check of selected context, not a scan of the whole database.

With `--project ID`, sources from that repository are checked. Cards from neighboring
projects may still enter through recall, where the project only raises
relevance; their sources from other repositories are marked unchecked.
Without `--project` or explicit target parameters, each identified repository is compared
with its own local HEAD. Combining `--base ... --check-sources` uses
the already resolved SHA of the diff target. Branches and HEAD are resolved to exact SHAs
for checking; no network refresh is performed.

Structured `source.git` and legacy file links
`git:FULL_SHA:path` are supported. For a legacy link, the repository must be unambiguously determined
from the card's stored scope; the current `--project` does not create new scope for it.
If a legacy link contains `sha256`, it must match the file at the stored
commit; a mismatch yields `unavailable`. A missing historical hash is separately
reported in the result.
A `git:FULL_SHA` link without a path remains unchecked: first select a file through
`sources commit`, then run a separate `sources git-check --ref REF
--source N --path FILE`. Checking does not attach new anchors to the record.

`source_checks` in each card contains source, check and omission
counts, `not_checked_reasons`, a `results` array and `results_omitted`.
Results use `unchanged`, `changed`, `deleted` or `unavailable`;
the number of unchecked Git sources is grouped by reason in
`not_checked_reasons`. Ordinary sources are counted separately in
`non_git_source_count` and do not count as Git checks. In `results`,
`source_index` is one-based within the full original array, including ordinary URLs.
`record_updated_at` binds the indices to the card version that was read.
The card's `read_more` opens the full record, while a result's `read_more` repeats
the check of a specific source. After the card changes, reread
the record and verify the index before a separate check.

`source_check_coverage` separately describes byte-check coverage.
Its `complete` does not become true when a source is unavailable, a Git source
is unchecked or results are omitted. It does not replace knowledge-selection `coverage`:
an empty search and incomplete source checking mean different things.
`resolved_targets` contains the full SHA and comparison mode for each repository
read; `counts` separates results by status.

Checks share a 20-second time limit for Git operations and the existing overall
brief JSON budget. Limit and timeout stopping reasons are reflected in coverage.
During packing, check details are removed first; `results_omitted` shows
omitted results even if they count toward completed checks.
A tight budget does not turn an omission into a successful check.

`--worktree` reads actual working-copy bytes. A change of HEAD by the end of checking
yields `unavailable`; an unchanged HEAD does not guarantee that files stayed unchanged during
the read. This is not an atomic snapshot of the entire working tree. For a stored
uncommitted source, its captured snapshot remains the original side.

`changed`, `deleted`, unavailable and unchecked Git sources add a
`needs_recheck` reason to the response. `unchanged` does not clear existing recheck reasons.
Changed bytes are a reason to revisit a conclusion's applicability; unchanged bytes
do not prove knowledge truth, dependency state or release status. Checking
does not promote `verified_at`, `knowledge_state` or `work_state` and does not replace
substantive reading of a source.

The command does not write memory, update `verified_at`, run models,
procedures, fetch or external URL reads. It combines available evidence;
the agent assesses semantic applicability within the current task.
