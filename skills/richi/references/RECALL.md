<a id="компактное-чтение-и-recall"></a>

# Compact reading and recall

English | [Русский](RECALL.ru.md)

Diagnose a known miss using [RECALL_DEBUG.md](RECALL_DEBUG.md).
For composed strict `--where` filters and explicit index building, see
[FILTERS.md](FILTERS.md).

If several records need to be read in full after searching, use
[`discover` and `fetch`](RETRIEVAL_TOOLS.md): first small cards for selection,
then complete selected records in one call. This is a separate presentation mode,
not a new ranking model; discovery does not replace evidence.

The new commands read one consistent database snapshot, do not change knowledge and do not access the network. No schema migration is required. Python 3.9+, standard library.

<a id="команды"></a>

## Commands

```sh
richi recall 'Почему выбрали локальный кеш?' --project service-example
richi recall 'ABC-123' --limit 8 --max-chars 16000
richi entry read task:ABC-123 --max-chars 6000
richi entry get task:ABC-123
richi entry get task:ABC-123 --history
```

`recall` accepts a question or technical keywords. `--limit` is 1–200, default 8; `--max-chars` is 2000–100000, default 16000. Characters in **the entire JSON on stdout** are counted, including indentation and the final newline; these are not tokens or UTF-8 bytes. The query is limited to 2000 characters.

`entry read` returns a compact current card; the default budget is 6000 characters. `entry get` returns the full current record **without history**. `entry get --history` also returns all previous revisions. For `entity get` and `edge get`, history is likewise explicitly enabled through `--history`. Only reading has changed: historical data is preserved. Older `search` and `context` remain available with their previous full output; `recall` is now the preferred first entry point for an agent.

Before writing changes, read full `get`, preserve original sources and fields, and pass `expected_updated_at`. A compact card must not be used as an update payload: it represents only part of a record.

<a id="как-отбирается-контекст"></a>

## How context is selected

1. Exact IDs, recorded issue keys and aliases receive high priority. Richi recognizes both `REC-17` and `REC17` when the store records the series. Other identifiers, such as `python3`, use ordinary whole-token matching.
2. Text retrieval uses FTS5 with weights for ID, title, Jira, aliases and tags. Additional lexical scoring explains matching terms. Without FTS5, Unicode scan is used. There is a small list of common Russian and English question words. Word forms match through Snowball stems for Russian and English (`соединениями` finds `соединения`, `retried` finds `retry`) at three quarters of the normal field weight; IDs, issue keys, numbers and compound tokens are never stemmed, and a number matches only as a whole token (`30` does not match `ATL-3010`). `ё` and `е` are equivalent.
3. A card must cover enough of the question: the IDF-weighted share of the query's informative words it matches must reach 0.40. Words that no entry contains weigh the most, so one incidental shared word is not enough. Exact IDs, issue keys and curated aliases bypass this check; issue-key questions keep their whole-key rule. Below 20 admissible entries the check counts words instead: two matched words for questions of three or more.
4. `--project` raises priority for project records while preserving the ability to find experience from neighboring services. It is **not a strict filter**. `search --project` remains available for strict entry filtering.
5. One hop along explicit sourced relationships is allowed from the top three confident results; weak candidates never seed it. Up to two result slots may go to related records. Automatic `belongs_to_project` relationships do not expand into all project records. Exact matches are protected from displacement by the graph.
6. Entities are searched by ID, title, summary, aliases and tags. Content is not duplicated into entries for indexing. An explicitly built index narrows lexical candidates; without it, scan remains available.
7. Up to eight `candidates` follow as a separate, unverified tier: cards that match an `--also` formulation of the question and, when the workspace built the optional semantic index, cards near in meaning. They never enter `results`. With the index, meaning also orders `results`: the lexical rank and the rank by meaning are fused, and the set of cards does not change. A card is compared by its fragments and stored questions, and the candidate's excerpt starts at the best-matching fragment. See [SEMANTIC.md](SEMANTIC.md).

Only `confirmed` is available by default. `--include-hypotheses` and `--include-superseded` enable their respective states separately. A filtered endpoint cannot enter results through a relationship. On schema 1, recall works without new entities or the graph.

<a id="ключи-задач"></a>

## Issue keys

A token is an issue key only when the store records it; its form decides nothing. `python3`, `sha256` and `gemma-4` are ordinary words until a record declares them. A record declares a key in two ways:

- `jira_key` of an entry. Despite its name, the field takes a key of any tracker in any format: `ABC-123`, `AB#123`, `#123`, `CU-8669abc`, `ПРОЕКТ-12`, `APP.WEB-12`.
- An entry or entity ID `task:<key>` or `jira:<key>`. Any such ID with a number counts, also a descriptive one: `task:phase-0` makes `phase-0` a key and `phase-1` an unknown issue.

A key always contains a digit and at least one other character. `jira_key: "N/A"`, the ID `task:backup` and a bare number such as `17` declare nothing and stay ordinary words; record a numeric issue the way the tracker shows it, for example `#17`. Records in every knowledge state count, and `--where` does not change which tokens are keys.

In a query, a key is a run without whitespace, at most 128 characters long, with no letter, digit or underscore next to it: `(ABC-123).`, a tracker URL and `feature/ABC-123-fix-login` all contain `ABC-123`, while `x_ABC-123` and `ABC-123x` do not. Case does not matter, and `ё` equals `е`; a mention spelled with `ё` in a text still falls under the FTS limitation described in [RECALL_DEBUG.md](RECALL_DEBUG.md). A key of two or more letters and a number has two equal spellings, `ABC-123` and `ABC123`; other formats match as recorded. At a position the longest run wins that is a recorded key or another number of a recorded series: with `WEB-12` and `APP.WEB-7` recorded, `APP.WEB-12` is an unknown issue of the `APP.WEB` series, not `WEB-12`.

A recorded key switches recall to whole-key mode: `selection.jira_mode` is `required_whole_key` and `selection.jira_keys` lists the keys.

- A record is a candidate only when its ID, `jira_key`, title, summary or an alias contains a whole key. `ABC-17` never returns `ABC-18` or `ABC-170`.
- The other words rank these results. Longer questions that mention a key can also yield unverified leads under `candidates`.
- A record whose `jira_key` is the key gets the reason `exact_jira_key`. A record whose ID is the key, `task:<key>` or `jira:<key>` also gets `canonical_issue_record`.

Another number of a recorded series is an unknown issue, not a set of words. With `ABC-123` recorded, `ABC-999999` returns only records that contain `ABC-999999`; when there are none, the answer is `no_match` with `selection.abstention_reason: no_matching_issue_key`. `AB#999` beside a recorded `AB#123` and `#999` beside `#77` behave the same way. A series is a recorded key without its final number, so a key that does not end in a number, such as `CU-8669abc`, starts none.

The same rule covers a technical token that continues a recorded series. In a store that records `HTTP-12`, `http2` and `http-404` are issues of the `HTTP` series, and only records that contain the whole token are returned. A store without recorded keys never enters whole-key mode. There a key that appears only in titles or texts is an ordinary word: it matches as a whole token, but `ABC123` and `ABC-123` are different words. Record it in `jira_key` to make it a key.

A word with a digit that is not a key matches as a whole token: `sha256` does not find `sha2560`, `gemma-4` does not find `gemma-40`, and `python3` still finds `python3.13`. It remains a technical subject of the question: a record that contains none of the question's identifiers (Latin words with a capital letter, a digit or `-_.:/`) is rejected, which `--explain` reports as `subject_guard`.

<a id="что-означает-выдача"></a>

## What the output means

Search for a rejected approach by topic, condition, rationale or measurement.
A `checkpoint` match puts the best matching current topic first. Historical
queries exclude live checkpoints. An exact task or issue ID also opens the preview on the task
card. For tasks shared across projects, select one with `--project` or
`--project-path`. The preview is limited to that project and up to three current
topics. `has_more` signals omitted topics. Follow `checkpoints.read_more` to
review the [full checkpoints](CHECKPOINTS.md) before acting.

`results` contains the original `id`, full `ref` (`entry:...` or `entity:...`), type, title, text excerpt, states, verification date, several sources, `match_reasons` and `read_more`. In `read_more`, command and ID are structurally separated: `{"command":"entry get","id":"task:ABC-123"}`. When launching from a shell, quote the ID correctly.

`summary_excerpt` consists of complete sentences from the original text. Under a limited budget, the beginning, sentences with caveats and the conclusion receive priority. This is a heuristic excerpt, not an automatically written new conclusion. `[…]` marks an omission. If a sentence itself exceeds the budget, it may be omitted entirely.

`is_excerpt` and `excerpt_note` warn that important conditions may be missing. **Before making a technical conclusion, read the full relevant record.** `sources_omitted` reports the number of sources outside the card; remaining links and their dates are not truncated. `source_count` refers to the whole record. `edges` contains available evidence for graph additions.

A card selected only through the graph is retained together with a direct match
and the connecting edge. If the budget cannot preserve this group, the neighboring
card is omitted. `truncated` also accounts for query and edge shortening and
reaching internal retrieval limits.

`budget` reports actual size, the limit and omitted result/edge counts. Under a tight budget, the excerpt is shortened and source count reduced to one first, then edges and card count. If even a whole source with a minimal card cannot fit, the card is omitted with a further-read command. In that case, `no_match=false` with empty `results` means a match was found but did not fit.

When nothing passes the coverage check, `no_match` is true, `selection.abstention_reason` is `below_coverage_threshold`, and up to three `weak_candidates` show the ref, title, coverage, matched and unmatched words and a read pointer. They are not answers: read one only to confirm that nothing relevant is recorded. `selection.absent_terms` lists question words that no entry contains. With fewer than 20 entries in the selected knowledge states, `selection.coverage_gate.min_matched_terms` is the number of distinct query terms a card must match. On larger stores, `selection.coverage_gate.threshold` is the minimum IDF-weighted share. The gate reports the number of rejected cards in `below_threshold`, and each weak candidate shows the rule that applied. Results that passed the check carry `coverage:N` in `match_reasons`. Under a tight budget weak candidates are dropped first and counted in `budget.omitted_weak_candidates`.

`candidates` are unverified leads, shown after the results with `candidates_note`. Each has `found_by` (`meaning`, or `also:N` for the N-th `--also` formulation), an excerpt and a read pointer; one found by meaning also has `similarity`, `fragment_start` and, when a stored question matched, `matched_question`. They are not counted in `candidate_count` or `no_match`, and under a tight budget they are dropped before results and counted in `budget.omitted_candidates`. When meaning ordered the results, `selection.order` is `words_and_meaning` and `match_reasons` carry `semantic_rank:N`.

`candidate_count` is the number of selected confident candidates, not the total database size. `no_match=true` means no record was found, not proof that the work never happened. `retrieval_score` ranks matches; it is not a truth probability or answer confidence.

<a id="понятия-и-неоднозначные-термины"></a>

With a local reranker, `recall --read-order URL` returns suggested sources in reading order. The first card includes up to two passages with character offsets. See the [semantic recall guide](SEMANTIC.md).

## Concepts and ambiguous terms

For a definition, use `recall 'Что такое Y?' --project PROJECT_ID`.
Short letter aliases are matched exactly among concepts; a letter inside another
word is not a match. Concepts sharing a name remain separate cards.
Their `project_ids` and project priority come only from direct confirmed
sourced `used_in` edges directed from the concept to the project.

If an alias matches several available concepts, the response includes
`ambiguity`: `detected`, `matched_aliases`, `concept_count`, `candidates` and
`omitted_candidates`. Alternatives show refs, titles, scopes and states.
The ambiguity flag survives even with `--limit 1`; the budget may shorten
the alternative list but does not turn the remaining alternative into the only meaning.
The project raises relevance without resolving ambiguity automatically.
Absence of `ambiguity` does not prove that meanings unknown to the database do not exist.

Rules for separating synonyms, contexts, versions and superseded definitions are
in [ENCYCLOPEDIA.md](ENCYCLOPEDIA.md).

<a id="если-первый-запрос-не-нашёл"></a>

## Several formulations in one call

`results` match the words of the question as asked. A question phrased in other
words, or in the other language than the card, can return nothing there although
the answer is recorded. Give other formulations of the same question in the same
call with `--also`, up to three:

1. 3–6 key terms the card would probably contain, each in the language it would be
   written in. Russian cards often keep English technical terms.
2. The question in the other language (Russian ↔ English).
3. The question reworded with synonyms and the usual technical vocabulary.

```sh
richi recall 'Why are overnight exports to the warehouse late?' \
  --also 'export delay night queue' \
  --also 'Почему ночная выгрузка на склад запаздывает?'
```

What the formulations match comes back in `candidates`, together with the cards
near in meaning when the workspace has a semantic index. A card that several
formulations or both channels agree on comes first, and `found_by` names what
found it. `results` and `no_match` still describe only the question as asked, so
a question about something unrecorded still returns no results.

Candidates are leads, not answers: read the full record and cite it only if it
states the asked detail. If neither `results` nor `candidates` state it, one more
call with different formulations is reasonable. After that, report that it is
not recorded.

In a private evaluation on about 300 real cards, on questions held out from all
tuning, one call with three formulations put the right card among the first eight
positions for 62% of the questions that shared no word with their card, against
19% for a single query before and 39% after four separate queries. Agents answered
98 of 111 held-out questions with 1.4 searches per question; with the earlier retry
procedure they answered 95 with 2.1.

<a id="актуальность-и-ограничения"></a>

## Currency and limits

`needs_recheck` with `recheck_reasons` marks a current-state question or missing verification date. Current-state detection is heuristic; absence of the flag does not prove freshness. `verified_at` does not replace a measurement, merge or release date. The agent checks current state in the source system; recall itself does not read issue trackers, repository hosting or production.

The system uses text and already stored relationships. Stemming covers inflection, not synonyms or translation, so lexical recall can miss a question phrased with different words or in the other language. Other formulations given with `--also` and the optional local semantic index add candidates for such questions, but they must be checked against the full record. See [Several formulations in one call](#если-первый-запрос-не-нашёл). Knowledge age should not automatically be treated as proof of staleness.

The FTS shortlist is limited to 160 candidates, and edge reads to 100 per anchor node. Relevant limits and truncation indicators are in `selection`. After explicit `search-index build`, exact routes and entity lexical candidates are selected through the index. Without the index or for unindexed records, scan is retained. A composed filter is applied before the shortlist and to graph additions; output limits do not bound all internal reading.

<a id="проверка-качества"></a>

## Quality checks

Public tests use synthetic records and temporary databases. Private
snapshots, real work questions and their expected outcomes are not distributed.
The protocol for reproducible comparisons and handling discovered misses is described
in [EVALUATION.md](EVALUATION.md).

This checks retrieval and context format. It does not confirm the truth of every record or current release status. Dataset questions are not hardcoded into the algorithm.
