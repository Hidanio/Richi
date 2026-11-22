# Semantic recall evaluation

English | [Русский](SEMANTIC_RECALL_EVAL.ru.md)

This is the measurement that comes before vector search (roadmap R2). It fixes the
corpus, question classes and metrics, so that every retrieval change is compared
with the previous one on the same data. It records two lexical states: the
original recall, and stage 1 (Russian/English stemming plus an IDF coverage gate
with labelled weak candidates). No embedding model, provider or vector index
exists in Richi yet.

## Corpus

[`evals/semantic_recall_cases.json`](../evals/semantic_recall_cases.json) is
entirely synthetic: four fictional projects (payments API, notifications, data
pipeline, mobile backend), 54 entries, 4 entities and 10 explicit edges. About half
of the cards are Russian with the English technical terms engineers actually use,
and half are English. Long procedures put their deciding exception at the end.
Sources are `example.test` references and are never fetched.

The fixture contains 177 questions in ten classes. Every class has `dev` and
`holdout` questions, and every split of the paraphrase, cross-lingual,
morphology and no-answer classes has questions in both languages:

| Class | dev / holdout | What it checks |
|---|---|---|
| `exact` | 6 / 6 | Issue keys, qualified and native IDs, aliases; the target must stay first (ATL-301 must not become ATL-3010) |
| `scope` | 5 / 5 | The same term in two projects; `--project` must put the in-scope card first |
| `state` | 5 / 5 | Superseded and hypothesis cards stay out by default and appear only when requested |
| `dense` | 5 / 5 | Near-duplicate neighbours; one detail selects the right card |
| `graph` | 3 / 3 | The second answer is reachable only through a sourced edge |
| `morphology` | 7 / 7 | Russian word forms and typos in both languages |
| `paraphrase` | 12 / 12 | Same language, **no shared word** with the expected card |
| `cross_lingual` | 12 / 12 | RU question → EN card and back, **no shared word** |
| `long_text` | 3 / 3 | The question targets the deciding exception at the end of a long card |
| `no_answer` | 53 / 8 | Plausible near-topic questions the corpus cannot answer |

Forty-five of the dev no-answer questions (`none-x-*`) were added in stage 0,
after the first coverage threshold had been proposed. Most ask about a detail of a
topic that is recorded: who owns the outbox relay, how the schema registry is
backed up, what a feature costs. They are deliberately harder than the original
sixteen.

The guard classes (`exact`, `scope`, `state`, `dense`, `graph`) must not regress.
`paraphrase` and `cross_lingual` form the semantic group, where vector search
is supposed to help.

"No shared word" is checked by the fixture validator rather than assumed. It
casefolds, maps ё to е, drops recall stopwords and compares five-character stems
of the query against the card's ID, title, summary, aliases, tags and issue key.
Like recall, it treats a short query word that starts a longer card word
(`out`/`outbox`) as shared.

Labels besides `expected_refs`:

- `expected_first`: the binding first result (required for exact, scope, dense and graph);
- `excluded_refs`: must not appear in the top eight;
- `acceptable_refs`: neutral. They are removed before ranking, so a useful sibling
  card neither counts as a hit nor pushes the answer down;
- `expected_no_match`: recall should abstain.

### Private holdout

The public holdout was visible while the first threshold was researched, so it
is no longer an independent test. A second, private holdout of 72 questions over
the same corpus plus 20 extra cards was written by a separate author who had no
access to the research notes, the thresholds or recall output. It lives in the
git-ignored `work/private-evals/` and is run with `--summary-only`, so the person
tuning recall sees only aggregates. Its classes: 24 no-answer (12 RU, 12 EN), 12
morphology, 6 exact, 4 scope, 4 state, 4 dense, 3 graph, 6 paraphrase, 6
cross-lingual and 3 long-text questions.

## Metrics

Each question runs through the normal CLI twice: `--limit 8` with the default
16,000-character budget gives the ranked answer, and `--limit 30` with a 100,000
budget gives candidate depth. Per question the report records the first relevant
rank, hit@1, reciprocal rank, recall@8, all@8, nDCG@8, recall@30 and excluded
refs returned; no-answer questions record a false positive when anything is
returned. Weak candidates are measured separately and never count as results:
`weak_hit_at_3` for answerable questions and `weak_output` for no-answer ones.
The coverage of every returned or weak card is kept in `signals` for
calibration. Summaries are grouped by split, group and class. Rates have Wilson
95% intervals, MRR has a deterministic bootstrap interval. With five to twelve
questions per class and split, the intervals are wide, so a single question is
not a result.

## Stage 1: stemming and the coverage gate

What changed in recall ([`recall.py`](../src/richi/recall.py),
[`stemming.py`](../src/richi/stemming.py)):

- **Word forms.** Snowball Russian and English (Porter2) stems, implemented from
  the published algorithm descriptions with the standard library. A stem-only
  match scores three quarters of the field weight. IDs, issue keys, numbers and
  compound tokens are never stemmed. The FTS shortlist adds the stem prefix, so
  `соединениями` reaches `соединения`.
- **ё.** FTS5 `unicode61` does not fold `ё`, while recall normalizes queries to
  `е`, so card words such as `отчёт` were unreachable. The shortlist now adds an
  `ё` variant for each `е`.
- **Numbers** match only as whole tokens: `30` no longer scores ATL-301 or ATL-3010.
- **Coverage gate.** A card enters `results` only if the IDF-weighted share of the
  question's informative words that it matches reaches 0.40. A word no entry
  contains weighs the most, so one incidental shared word is no longer enough.
  Exact IDs, issue keys and curated aliases bypass the gate; issue-key questions
  keep the whole-key rule. Below 20 admissible entries IDF is unstable, so the gate
  counts words instead (two matched words for questions of three or more).
- **Weak candidates.** When nothing passes, recall returns `no_match` with up to
  three `weak_candidates` (coverage, matched and unmatched words, read pointer) and
  `abstention_reason: below_coverage_threshold`. They never seed graph expansion.
  `selection.absent_terms` lists question words that no entry contains.

### Choosing the threshold on dev only

The research proposed 0.30 from a simulation over the original sixteen no-answer
questions. On the new dev questions it left 24 of 45 false positives, so the
threshold was swept on dev:

| Threshold | New dev no-answer FP | Original dev no-answer FP | Dev answerable losses |
|---|---|---|---|
| 0.30 | 24/45 | 1/8 | none |
| 0.35 | 18/45 | 1/8 | none |
| 0.40 | 15/45 | 1/8 | none |
| 0.45 | 11/45 | 0/8 | none |
| 0.50 | — | — | loses `dense-access-ttl` (coverage 0.47) |

Following the protocol, the strictest value that loses nothing on dev (0.45) was
backed off by one grid step: **0.40**. Neither holdout was looked at.

### Results (2026-11-06)

Reports: [lexical baseline on 177 questions](../evals/results/semantic-recall-lexical-177-2026-11-06.json)
and [stage 1](../evals/results/semantic-recall-stage1-2026-11-06.json), same
fixture hash, commit `d612f65` plus this change, disposable environment with the
checkout installed normally. Zero errors; recall left the database unchanged.
The first baseline on the original 132 questions remains in
[`semantic-recall-lexical-2026-11-06.json`](../evals/results/semantic-recall-lexical-2026-11-06.json);
the stage-0 evaluator reproduced its `returned_refs` for all 132 questions.

| Class | dev, before → after | holdout, before → after |
|---|---|---|
| morphology, hit@1 | 4/7 → **7/7** | 1/7 → **7/7** |
| no_answer, false positives | 40/53 → **16/53** | 4/8 → **1/8** |
| — original 16 questions | 4/8 → 1/8 | 4/8 → 1/8 |
| — new 45 questions | 36/45 → 15/45 | — |
| exact / scope / graph, hit@1 | all first → all first | all first → all first |
| guard group, hit@1 | 23/24 → 23/24 | 21/22 → 21/22 |
| long_text, hit@1 | 3/3 → 3/3 | 0/3 → 0/3 (all@8 0.33 → 0.00) |
| cross_lingual, all@8 | 0.17 → 0.00 | 0.25 → 0.08 |
| paraphrase, all@8 | 0 → 0 | 0 → 0 |

CLI latency per question rose from p50 183 ms / p95 300 ms to p50 197 ms / p95
356 ms; the coverage IDF costs one extra aggregate FTS statement per question.
`--compare` reports no guard regressions. The public acceptance cases
(`evaluate_recall.py`) still pass 7/7.

On the private holdout, before → after:

| Class | Result |
|---|---|
| no_answer, false positives | 20/24 → **7/24** (13 fixed, 0 new) |
| morphology, hit@1 | 5/12 → **8/12** (3 improved, 0 worse) |
| exact, scope, state, dense, graph | all first before and after; no regressions |
| long_text, hit@1 | 2/3 → 2/3 |
| paraphrase, cross-lingual | 0/6 → 0/6 each |

### Stage 1 criteria

| Proposed criterion | Outcome |
|---|---|
| Morphology hit@1 ≥ 12/14 on holdout | Met on the public fixture (14/14); the private holdout reaches 8/12 |
| ≤ 1/8 no-answer false positives per split (original questions) | Met: 1/8 dev, 1/8 holdout |
| ≤ 4/40 false positives on the new dev no-answer questions | **Not met: 15/45** |
| `--compare` without guard regressions | Met on public and private holdouts |
| long_text ≥ 3/6 | Met (3/6), but the holdout question that matched only through `SMS` left the top eight |
| Graph-mediated RU↔EN hits visible in weak@3 | **Not met: 0.** The weak tier shows the weak seeds, not their graph neighbours |
| p50 ≤ 210 ms | Met: 197 ms |

What this shows:

- **Stemming fixes inflection completely on the public fixture** and helps on the
  private one. It does nothing for paraphrase and cross-lingual questions, as
  expected: they share no stem by construction.
- **The coverage gate removes most single-word false positives.** What remains
  are questions about a missing detail of a recorded topic. Their top card covers
  42–72% of the question, while true dev answers start at 47%, so no lexical
  threshold separates them. These cards are at least relevant context; the agent still has to
  notice that the asked detail is absent, which `absent_terms` helps with.
- **The five cross-lingual hits of the original baseline were graph luck** from
  single-word seeds. The gate removes them; they come back only with a semantic
  channel or agent-supplied translations (stage 2).

## Stage 3: optional semantic candidates

### Scale corpus

[`semantic_recall_scale_cases.json`](../evals/semantic_recall_scale_cases.json)
adds 242 hand-written synthetic cards (six projects, 121 RU / 121 EN, many
near-topic distractors) and 64 questions to the fixture above: 296 entries and
241 questions. A label review after a judge pass marked 11 cards that also
legitimately answer as `acceptable_refs` and reworded one card. Thresholds were
not retuned. On it stage-1 lexical recall keeps its guards (no regressions),
reaches 10/11 morphology on both splits and cuts no-answer false positives from
53/61 and 14/16 to 24/61 and 8/16; semantic questions stay at 0/80.

### Model and judge experiments

Offline probes ran through LM Studio on 127.0.0.1 (GGUF models from ggml-org with
verified SHA-256). Vector-only retrieval, semantic group:

| Model | Cards | hit@1 dev / holdout | recall@8 dev / holdout | AUROC of top-1 cosine for no-answer |
|---|---|---|---|---|
| nomic-embed-text-v1.5 (English) | 58 | 0.08 / 0.25 | 0.29 / 0.33 | 0.57 / 0.75 |
| embeddinggemma-2 | 58 | 0.83 / 0.71 | 1.00 / 0.96 | 0.73 / 0.88 |
| embeddinggemma-2 | 296 | 0.53 / 0.55 | 0.93 / 0.82 | 0.64 / 0.58 |
| bge-m3 | 58 | 0.88 / 0.83 | 1.00 / 0.96 | 0.68 / 0.83 |
| bge-m3 | 296 | 0.70 / 0.65 | 0.93 / 0.90 | 0.60 / 0.64 |

Multilingual models find paraphrase and RU↔EN answers; bge-m3 holds up better as
the corpus grows. A cosine threshold cannot tell unanswerable near-topic questions
from answers, so semantic hits cannot become confident results by score.

A local LLM judge (Gemma 4 E4B, YES/NO per card) over the top-5 bge-m3 candidates
and the lexical results put 59/80 semantic answers first on the 296-card corpus,
with 36/79 no-answer false positives against 33/79 for lexical recall alone. It
accepted 97% of expected cards but also some near-topic card for 31–43% of
no-answer questions. In Richi the calling agent, a stronger model, does this check.

### Design

`richi semantic-index build --endpoint http://127.0.0.1:1234/v1 --model text-embedding-bge-m3`
opts a workspace in; see [SEMANTIC.md](../skills/richi/references/SEMANTIC.md).
Only loopback endpoints are accepted. Vectors live in a derived table keyed by
card ref and the hash of the embedded text, so an edited, filtered or deleted card
never surfaces through an old vector. Recall adds up to five `semantic_candidates`
as a separate labelled tier: never mixed into `results`, skipped for issue keys and
exact routes, first to go under a tight budget, and an unreachable endpoint only
sets `selection.semantic.status` to `unavailable`.

### Results through the CLI (bge-m3, 2026-11-07)

| Set | Semantic answer in the 5 candidates | Guard regressions vs stage 1 | p50 latency |
|---|---|---|---|
| public dev / holdout | 24/24 / 21/24 | 0 | 342 ms |
| scale dev / holdout | 36/40 / 34/40 | 0 | 357 ms |
| private holdout | 12/12 | 0 | 345 ms |

Lexical results, their false positives and every guard are unchanged; stage 1
answered at most one of these semantic questions. Every no-answer question also
receives candidates by design, so the answer depends on the agent reading them.
Reports: [public](../evals/results/semantic-recall-stage3-bge-m3-2026-11-07.json),
[scale, stage 1](../evals/results/semantic-recall-scale-stage1-2026-11-07.json),
[scale, stage 3](../evals/results/semantic-recall-scale-stage3-bge-m3-2026-11-07.json).
How often a real agent cites a candidate that does not state the asked detail is
measured in stage 4.

## Stage 4: fragments and repeated queries

### Why

The synthetic cards are short: 116 characters at the median. A snapshot of a
real workspace showed what they could not: 276 entries and 30 entities with a
median summary of 2.7 thousand characters and the longest of 40 thousand. Four
independent agents wrote 272 questions from 120 randomly chosen cards without
seeing recall: 120 natural questions, 60 paraphrases and 60 other-language
questions that share no word with their card, and 32 questions with no answer.
The snapshot and the questions stay in the git-ignored `work/private-evals/`;
only aggregates are reported.

On this snapshot stage 3 put the right card among the five candidates for 27 of
120 semantic questions, against 45 of 48 on the public corpus. Cards longer than
10 thousand characters are 9% of the store and took 63% of the candidate slots:
one vector for a long card is near every question.

### What was measured (bge-m3, private snapshot)

| Change | Semantic questions with the right card shown |
|---|---|
| Stage 3: one vector per card, one query | 27/120 |
| Fragments of 1500 characters, one query | 52/120 through the CLI, 54/120 in the offline prototype |
| Stage-1 lexical recall alone with three blind rewrites of the query | 52/120 |
| Fragments with three blind rewrites | 106/120 in the offline prototype |

- **Rewrites.** Agents that saw only the question wrote three variants: the
  other language, synonyms, and 3–6 key terms. Key terms helped most.
- **Equal reading load.** Rewrites beat a deeper candidate list: 20 candidates
  for one query showed the right card for 77/120 questions, three rewrites with
  five candidates each for 106/120.
- **Rejected.** Penalties for hub cards (a correction for the number of
  fragments, CSLS) did not help at five candidates on a held-out half of the
  questions. Fragments of 800 characters were not better than 1500.
- **Not implemented.** Reordering lexical results by fused lexical and semantic
  ranks (RRF) put the right card first for 111/120 natural questions against 97/120.

### Blind end-to-end check

Sixteen agents (Claude Sonnet), each with nine or ten questions, had only a
search command (stage-1 recall plus five fragment candidates, at most four
queries per question) and a read command. They followed the procedure in
[RECALL.md](../skills/richi/references/RECALL.md#если-первый-запрос-не-нашёл).
A separate judge model reviewed the citations outside the labels.

| | Stage 3, one query | Stage 4 procedure |
|---|---|---|
| Semantic questions answered correctly | 22/120 | 111/120 |
| Citations of a card that does not answer | 3 | 6 |
| No answer given | 95 | 3 |
| No-answer questions with any citation | 0/32 | 0/32 |

Agents used 1.7 queries per answerable question and 3.0 per unanswerable one.
The right card appeared on the first query for 49 questions and on the second
for 51 more. All 585 tool calls were audited: agents used only search and read.

### Results through the CLI (bge-m3, 2026-11-13)

| Set | Semantic answer in the 5 candidates | Guard regressions vs stage 3 | p50 latency |
|---|---|---|---|
| public, dev and holdout | 45/48, the same as stage 3 | 0 | 334 ms |
| scale, dev and holdout | 70/80, the same as stage 3 | 0 | 346 ms |
| private snapshot | 52/120, stage 3: 27/120 | natural and no-answer classes unchanged | 845 ms |

Short cards are one fragment each, so the synthetic sets do not change. Reports:
[public](../evals/results/semantic-recall-stage4-bge-m3-2026-11-13.json),
[scale](../evals/results/semantic-recall-scale-stage4-bge-m3-2026-11-13.json).

Stage 5 measured part of what this stage left open: formulations without an
embedding model, at the level of retrieval, and queries from real agent sessions.
An end-to-end agent check without a model is still missing.

## Stage 5: one call instead of several

### Why

Stage 4 reached its accuracy through repeated queries: about two calls for an
answerable question and three for an unanswerable one. Three more observations
came from outside the synthetic corpus:

- The session history of real agents on the measured store has 52 distinct recall
  queries. They are keyword lists, not questions: 4% are phrased as questions,
  the median is six words, 48% are Latin only, 40% mix Russian and English and
  23% carry an issue key.
- A parallel study on another real store found that the coverage gate moves the
  right card out of `results` when a question shares only part of its words with it.
- Results were ordered by words alone, although the semantic index already knew
  which of them is nearest in meaning.

### What changed

1. **Order by words and meaning.** `results` still holds only the cards that
   match the words of the question as asked. Their order fuses the lexical rank
   with the rank by meaning (reciprocal rank fusion); the set does not change. A
   lookup of one or two words keeps the lexical order.
2. **Several formulations in one call.** `--also` takes up to three other
   formulations of the same question. What they match by words, and the cards
   near in meaning, come back as up to eight labelled, unverified `candidates`,
   fused by rank so that a card several sources agree on comes first. The tier
   replaces `semantic_candidates`. Formulations never add to `results`: on the
   development questions without an answer that raised non-empty results from
   72% to 97%.
3. **Questions a card answers.** `semantic-index questions` stores them as search
   hints beside the vectors. A later question is compared with them as with
   fragments.
4. **Issue keys.** The compact spelling `ABC17` is an issue key only where `ABC`
   issues are recorded, so `python3` and `sha256` stay ordinary words. A question
   that merely mentions a key still gets candidates.
5. **Cost.** Lexical matching uses plain string search and scores a term once per
   card: one call takes 0.21 s in process against 0.35 s.

### Protocol

The store is the same private snapshot: 297 confirmed cards. Its 172 cards
without earlier questions were split by a hash of the card reference, before any
query existed, into a development part (98 cards) and a holdout (74 cards).

- **Queries.** Five agents (Claude Opus) that saw only their cards wrote four
  queries per card with a verbatim answer marker: a question in the card's words,
  a question sharing no content word with the card (in its language or the other
  one), a colleague's question that names one or two things from the card, and
  an agent's keyword query. They also wrote questions without an answer: near
  (the topic is recorded, the detail is not) and far.
- **Stored questions.** Ten other agents (Claude Sonnet) that never saw the
  queries wrote 1170 questions in two languages for all cards; the first three
  per card were indexed.
- **Formulations.** Seven agents that saw only a query wrote its key terms, its
  translation and a rewording.
- **Decisions.** Parameters were chosen on the development sets (708 queries)
  with split-half checks, the code was frozen in one commit, and the holdout
  (332 queries) was run once. Comparisons on the same queries are paired, with an
  exact two-sided sign test.

Every tool call of the writers was audited: they read only their own packet.

### Results on the holdout (bge-m3, 2026-11-15)

One call each, compact JSON output. "First eight" counts positions in reading
order: results, then candidates.

Questions that share no content word with their card, 74:

| System | Right card first | In the first eight | Shown at all | Cards in the answer |
|---|---|---|---|---|
| 1.1.0 | 0% | 2.7% | 2.7% | 6.0 |
| Stage 4, one call | 8.1% | 18.9% | 21.6% | 6.3 |
| Stage 4, four separate calls | 8.1% | 39.2% | 66.2% | 20.6 |
| Stage 5, the question alone | 14.9% | 40.5% | 45.9% | 8.9 |
| Stage 5, with key terms | 20.3% | 62.2% | 67.6% | 8.9 |
| Stage 5, with three formulations | 25.7% | 62.2% (CI 51–72) | 64.9% | 8.9 |

Stage 4 against stage 5 with three formulations, in the first eight: 32 questions
gained, none lost. One stage-5 call against four stage-4 calls: 17 gained, none
lost, and the same coverage with 8.9 cards instead of 20.6.

The other classes, 74 queries each:

| Class | Metric | 1.1.0 | Stage 4 | Stage 5, question | Stage 5, three formulations |
|---|---|---|---|---|---|
| Colleague's question | first | 55.4% | 45.9% | 62.2% | 60.8% |
| | in the first eight | 93.2% | 87.8% | 90.5% | 93.2% |
| Agent's keyword query | first | 66.2% | 66.2% | 71.6% | 71.6% |
| | in the first eight | 98.6% | 97.3% | 97.3% | 97.3% |
| Question in the card's words | first | 71.6% | 75.7% | 85.1% | 83.8% |
| | in the first eight | 93.2% | 97.3% | 97.3% | 97.3% |

- Stage 4 was worse than 1.1.0 on colleagues' questions: the coverage gate
  removed right cards from results. Stage 5 puts the right card first more often
  than both (15 gained, 3 lost against stage 4, p = 0.008) and has it in the
  first eight as often as 1.1.0.
- All 296 answerable queries, stage 4 against stage 5 with three formulations:
  first 49.0% to 60.5% (46 gained, 12 lost), in the first eight 75.3% to 87.5%
  (36 and 0), shown 77.0% to 89.9% (40 and 2).
- Questions without an answer, 36: `results` are non-empty for 69.4% in stages 4
  and 5 alike, against 97.2% in 1.1.0. All 21 near questions get results in
  every version.
- Without an embedding model, three formulations put the right card in the first
  eight for 35.1% of the questions without shared words, against 2.7% in 1.1.0.

### Blind end-to-end check on the holdout

Twenty-four agents (Claude Sonnet) answered 147 holdout questions per version: 74
without shared words, 37 colleagues' questions and 36 without an answer. They saw
the real JSON output and read whole records. Stage 4: at most four searches with
the retry rule. Stage 5: at most two searches, each with up to three
formulations. Three judges (Claude Opus) that knew neither the labels nor the
version reviewed the 43 distinct citations outside the labels: 37 answer the
question, 6 partly, none is wrong.

| | Stage 4 | Stage 5 |
|---|---|---|
| Correct answers, questions without shared words | 60/74 | 63/74 |
| Correct answers, colleagues' questions | 35/37 | 35/37 |
| Correct answers, all answerable | 95/111 (85.6%) | 98/111 (88.3%) |
| Citation of a card that does not answer | 2 | 3 |
| "Not recorded" although it is | 14 | 10 |
| No-answer questions with a citation | 4/36 | 3/36 |
| Searches per question | 2.06 | 1.37 |
| Tool output read per question | 35.8k characters | 27.5k characters |
| Agent tokens per question | 20.2k | 16.7k |
| Labelled card shown by the first search | 50/111 | 86/111 |

Accuracy is not lower and not significantly higher: 7 questions gained, 4 lost
(p = 0.55). The same accuracy costs a third fewer searches and 17% fewer tokens.
Of the citations on no-answer questions, the judges accepted two per version as
real answers, so those labels were wrong; the rest are partial. All 983 tool
calls were audited: two stage-4 calls broke the rules (a malformed compound
command and a refused attempt to search a saved output), and two stage-5 agents
read the saved copy of their own oversized read output.

### Real queries and the synthetic sets

- **Real queries.** For 25 real queries the record the agent read afterwards is
  known. It is shown for 22 in every version, first for 14 in 1.1.0 and stage 4
  and 13 in stage 5. Stage 5 brings no gain on keyword queries, which words
  already serve; the sample is small and its labels favour 1.1.0.
- **Synthetic sets.** No guard regressions against stage 4, the same no-answer
  false positives (17/61 and 32/77), semantic answers among eight candidates
  46/48 and 73/80. Reports:
  [public](../evals/results/semantic-recall-stage5-bge-m3-2026-11-15.json),
  [scale](../evals/results/semantic-recall-scale-stage5-bge-m3-2026-11-15.json).

### What each part adds

Questions without shared words, right card in the first eight of one call:

| Variant | Old development set, 120 | New development set, 98 | Holdout, 74 |
|---|---|---|---|
| Stage 4 | 43.3% | 18.4% | 18.9% |
| Stage 5 without stored questions, the question alone | 50.0% | 21.4% | 20.3% |
| Stage 5, the question alone | 65.0% | 32.7% | 40.5% |
| Stage 5 without stored questions, three formulations | 77.5% | 48.0% | 54.1% |
| Stage 5, three formulations | 85.0% | 56.1% | 62.2% |
| Stage 5 without a model, three formulations | 42.5% | 25.5% | 35.1% |

The holdout row without stored questions was run after the final measurement and
informed no decision. The new questions are harder than the old ones: another
model wrote them, without tuning them to zero word overlap.

### Not adopted

- Formulation matches in `results`: see above.
- A lower coverage gate: at 0.30 the development questions without an answer got
  non-empty results in 87.5% of cases, at 0.25 and below in 97%.
- Stored questions as aliases or inside the summary: almost no lexical effect,
  and aliases are reserved for observed terminology.
- The mean of a card vector and its best fragment: 46/120 against 54/120.
- A larger output budget: no change in the first eight.

## Running and comparing

Use the Python of a disposable virtual environment with the checkout installed
normally (see [evals](../evals/README.md)):

```sh
python evals/evaluate_semantic_recall.py --validate-only
python evals/evaluate_semantic_recall.py --output /tmp/richi-semantic.json
python evals/evaluate_semantic_recall.py --split dev --output /tmp/richi-semantic-dev.json
python evals/evaluate_semantic_recall.py --compare BASE.json NEW.json
```

`--recall-args` passes extra recall arguments to every question, `--case-args
FILE` maps case IDs to arguments for that question only (for agent-supplied
query variants), and `--prepare` runs a Richi command once after seeding
(repeatable). `--summary-only` prints aggregates only, for private holdouts;
`--output` still receives the full report.

`--compare BASE NEW` pairs two reports of the same fixture and case set. It
reports the MRR difference with a bootstrap interval and improved/worsened counts
per split, group and class, plus new and fixed no-answer false positives. It
exits 1 when a guard question loses its first result or a required result,
returns an excluded card, or stops abstaining.

## Decision rule for R2 (proposed)

Tune only on `dev`. A later mode (agent-supplied variants, hybrid search) becomes
a candidate for the default only if, on the public `holdout` and the private
holdout:

1. semantic-group MRR improves and the paired interval excludes zero;
2. `--compare` reports no guard regressions;
3. no-answer false positives do not exceed the stage-1 baseline (1/8 public
   holdout, 7/24 private) without an explicit, documented threshold decision;
4. latency stays within a budget agreed before the run.

If the expected card is in the top 30 but not the top eight, the next step is
ranking (fusion weights or a reranker); if it is missing even at depth 30, the
next step is the model or the card representation. Thresholds chosen on dev are
re-checked once on the private holdout, never tuned on it.

## Limitations

- About sixty cards: absolute scores say nothing about production recall, and
  per-class intervals are wide.
- The public holdout informed the first threshold proposal, so only the private
  holdout is an independent check, and only while nobody tunes on it.
- The stemmers follow the published Snowball descriptions but were not compared
  with the official Snowball test vocabulary.
- IDF counts entries only; entities do not contribute to word frequencies.
- Latency includes a fresh CLI process per question; it is not an engine benchmark.
- The snapshot's semantic questions were written to share no word with their
  card. A rewrite largely restores ordinary wording, so real questions may gain less.
- The stage-4 blind check used one agent model, batches of nine or ten questions
  in one context and a prototype read command; a model, not a person, judged the
  citations outside the labels. Its 32 no-answer questions bound the false
  citation rate only below 11%.
- Stage 5 was measured on one store with one embedding model. Its holdout is
  spent: it is no longer blind for later tuning.
- The labels name one card per question, while several often answer it: judges
  accepted 37 of 43 citations outside the labels. Retrieval metrics therefore
  understate every version; the end-to-end check does not depend on this.
- The no-answer labels came from the query writers; two of the 36 holdout
  questions turned out to have an answer.
- The stored questions were written for the whole store at once, not while
  recording cards, and the 25 real queries with a known read record are few and
  favour 1.1.0, whose output the agents were reading.
- In the stage-5 end-to-end check the read output of the largest cards exceeded
  the agents' display limit in both versions.
