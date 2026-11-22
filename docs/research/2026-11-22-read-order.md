# Ordering sources for reading in Richi

22 November 2026. Local BGE-M3 retrieval followed by BGE-reranker-v2-m3 put the labelled source first on **92 of 120** new questions about real project cards. Stage 5 did so on 69 and current main on 63. Of those 92 correct first sources, 86 displayed the labelled answer in their passages. [Русская версия](2026-11-22-read-order.ru.md)

## Evaluation

The main baseline was `93891ad`, stage 5 was `e9646d1`, and the experimental CLI was built from `7eebd33` after merging main into the branch. Each installed CLI received the original question, a limit of eight and a compact JSON budget of 16,000 characters. All used disposable environments and the same database snapshot. Method order was shuffled per question.

The snapshot held 306 entries and entities, including 297 confirmed records. The index held 1,246 fragments and 1,706 retrieval questions. Each positive case used a different project card. All 120 sources were disjoint from the 88 sources in the preceding two real-card evaluations. Local Qwen3-4B wrote a question from a card passage and supplied a verbatim answer. The script checked the quotation and screened for duplicates or near-duplicates of earlier questions and index hints. A second prompt to the same model checked whether the answer addressed the question. Cases and criteria were hashed before retrieval. The positive sources carried 18 distinct project labels, with the most frequent on 51 of the 120 cards. A card could have multiple labels.

Half the positive questions used the language of their source passage and half used the other language. Sixty additional questions asked for a particular attribute absent from a named card. Its complete text was checked for that attribute. These cases assess abstention about the named source. Live questions asked before reading a card may have a different distribution. The author and verifier used the same model weights.

## Choosing a source

The ordinary list consists of visible results followed by candidates. The new mode alternates between this list and the top twenty BGE-M3 sources until it has eight distinct cards. A local cross-encoder reads the original question alongside each title and its best body fragment, up to 1,500 characters. The CLI shows up to two verbatim passages of the first ranked card with character offsets into its summary.

| Method | Correct source first | In first eight | MRR@8 |
| --- | ---: | ---: | ---: |
| main | 63/120 | 94/120 | 0.613 |
| Stage 5 with BGE-M3 | 69/120 | 93/120 | 0.643 |
| Merged branch with ordinary retrieval | 69/120 | 93/120 | 0.643 |
| Merged branch with `--no-semantic` | 54/120 | 75/120 | 0.509 |
| BGE-M3 alone, fragments and hints | 77/120 | 104/120 | 0.718 |
| Reciprocal rank fusion of lexical and dense lists | 69/120 | 107/120 | 0.674 |
| **New CLI reranking eight cards** | **92/120** | **107/120** | **0.813** |
| Reranking the union of eight ordinary and twenty dense candidates | 93/120 | 114/120 | 0.840 |

Against stage 5, first position improved on 29 questions and regressed on six. The paired gain was **19.2 percentage points**, with a 95% bootstrap interval from **+10.0 to +28.3**. Top-eight hits increased on 15 questions and decreased on one, a gain of **11.7 points**, interval **+5.8 to +17.5**. The preregistered criteria were a first-place gain of at least ten points with an interval above zero, and exclusion of a top-eight loss greater than three points. Both passed. Intervals resampled questions 10,000 times. Some cards belonged to the same projects.

| Passage → question language | Questions | main first | Stage 5 first | New CLI first |
| --- | ---: | ---: | ---: | ---: |
| Same language | 60 | 40 | 42 | 50 |
| Russian → English | 39 | 20 | 21 | 30 |
| English → Russian | 21 | 3 | 6 | 12 |

Reranking four candidates yielded 90 first-place hits and 101 hits among the four shown. Skipping the second pass when the ordinary and dense lists agreed on first place would save 70 of 120 calls. This simulation yielded 90 first-place and 105 top-eight hits. The implemented CLI used eight candidates.

## Locating misses

The 28 first-place misses included 13 sources outside the eight-card shortlist and 15 ranked below first within it. The expanded pool contained 116 of the 120 labelled sources. The four it missed had dense ranks 23, 26, 27 and 113.

Given the correct source in advance, its best dense window contained the quotation in 101 of 120 cases. Two windows covered 111, three covered 115, and at least one existing window covered the quotation in every case. With the actual retrieved source, the first displayed window contained the labelled answer in 83 of the 92 correct first sources, and either window in 86.

Scoring required the labelled source. Of 35 quotations of at least 24 characters, seven occurred verbatim in multiple cards. In one case a different first source contained the same long quotation. Accepting alternative sources would require judging their context.

On the earlier 40 questions, increasing dense depth from 20 to 30 before union and reranking raised source availability from 36 to 38. All 40 previous first positions at depth 20 were reproduced. First-place hits increased from 28/40 to 29/40, and top-eight hits from 35/40 to 36/40. This was an exploratory check on previously used cases.

## Synthetic control

On the earlier 48-card synthetic corpus and its 48 paraphrased questions, main scored 8/48 first and 10/48 in the top eight. Stage 5 and the new mode each scored 46/48 first and 48/48 in the top eight. The additional first-place gain from reranking appeared on real project cards.

## Checking support for an answer

All 60 questions about an absent attribute returned a reading list. An experimental Qwen3-4B reader saw the question, title and displayed passages of the first source. It extracted a short quotation or abstained. The script checked verbatim containment and a second prompt checked the subject and requested attribute. This reader ran only in the evaluation.

| Measure | Result |
| --- | ---: |
| Accepted a positive case | 99/120 |
| Labelled source among accepted cases | 82/99 |
| Both source and strict answer match among accepted cases | 68/99 (68.7%) |
| Strict correct coverage of answerable questions | 68/120 (56.7%) |
| False confirmations on named-source absent attributes | 0/60 |
| One-sided exact 95% upper bound on these negatives | 4.87% |

The strict match required one normalized answer span to contain the other at word boundaries. Alternative sources or valid wordings can lower agreement. A verbatim passage can also describe a different attribute. The negative criterion passed on these cases. The correct coverage fell below the preregistered **70% (84/120)** minimum for automatically confirming answers.

## Latency

On the 120 positive questions, median end-to-end CLI time rose from 1.94 to 3.04 seconds, and p95 from 3.48 to 7.23 seconds. Median paired additional time was 1.00 second, p95 4.58 seconds. Repository tests were running during the benchmark.

After tests and answer checking completed, 24 questions were selected equally from the two language groups. Both commands ran twice on each, alternating order. Across 48 pairs, median latency was 1.30 seconds for ordinary retrieval and 3.77 seconds with reranking. The respective p95 values were 1.99 and 4.75 seconds. Median paired additional time was **2.36 seconds**, p95 **3.21 seconds**, exceeding the interactive budget of **1.5 seconds at p95**. All 96 calls reproduced their original source order. After the loaded search models had been idle for 584 seconds, the first reranked call took 2.87 seconds. These measurements are from one macOS arm64 machine with local Q8 models.

In the main benchmark the four-document reranker request alone took 0.45 seconds at the median and 2.07 seconds at p95. The expanded pool took 2.60 and 11.53 seconds respectively. End-to-end figures above include process startup, database access and dense retrieval.

## Decision and next experiment

The experimental `semantic_recall_read_order` branch exposes `recall --read-order URL` for choosing a source to read first. Check the passage against the question and fetch the full record when needed. [Local semantic retrieval guide](../../skills/richi/references/SEMANTIC.md)

1. Test conditional reranking through the CLI on new cases. Channel agreement could save 70 calls at a cost of two first positions in the simulation. Include a separate English-passage/Russian-question group, which scored 12/21 first here.
2. When the channels disagree, evaluate greater candidate depth or an additional passage under the same time budget. The expanded pool produced seven additional top-eight hits and one additional first place. Given the right source, a third window covered four extra quotations.
3. Before testing automatic answers again, collect independent questions asked before reading the card, natural nearby topics with missing facts, and human judgements of alternative sources. Measure correct coverage, false confirmations and latency. The present holdout has now been used for error analysis.

The installed Python, SQL and HTML files matched their Git revisions byte for byte across 72 files on main, 74 on stage 5 and 75 on the experimental branch. Private input manifest SHA-256 is `dcae82b0d8a2c48a3cba3e355abe8234dfa5ffbae606d1fabd8949f51566b40a`. Branch validation covered 1,365 discovered unit tests including two expected skips. Three test modules timed out under load and passed on rerun. All seven public recall cases passed.
