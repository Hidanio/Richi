# Public synthetic evaluations

English | [Русский](README.ru.md)

## Engineering writing

Start with the [API reference](writing_technical/api.txt) and the [interrupted import](writing_technical/recovery.txt). Give the editor one source file. Give a reader the resulting document and the questions from the [reviewer key](writing_technical/reader_questions.json). Use case `a` for the API. For recovery, supply the questions from case `b` and the four terminal snapshots in `reader_inputs` so the operator can see the state of the batch. Keep the expected answers with the reviewer. Ask what the caller will observe or what command the operator will run in each state. Then compare those answers with the key. Record an unsupported guarantee or an unsafe retry separately, even if the rest of the document reads well.

The [eight editing tasks](writing_cases/) cover report conclusions, a plan and a Python docstring. Give the editor one numbered input file and the skill under test. Keep the input in its original language. Keep the [scoring key](writing_rubric.json) with the reviewer. To compare revisions, use the same model and first-attempt budget, start fresh sessions and let each editor choose its own references.

Hide the revision names and vary the order of the drafts. For each case, score the four facts independently and record any critical error, with the phrase that caused it. Check the requested language and format. Ask which version makes the reader’s decision easier and allow a tie. Report results by task so a more precise report does not mask a broken caller contract. Use fresh material for assessing changes tuned on these cases.

To check the reviewer, use the [four calibration pairs](writing_calibration.json). Each contains a verified answer and one replacement that introduces a critical error. Make both versions, hide the key, shuffle them and score them against the task. Record missed errors and false alarms separately from the editor’s results.

For a full report, give the editor the [live-caption trial notes](writing_long_report/input.txt). Keep the [eight reader questions and answer key](writing_long_report/reader_tasks.json) with the reviewer. Ask the reviewer to locate the decision, recover the measurements for each window and identify the source behind each conclusion. Record where each answer appears. The example.test links are synthetic. Check their targets against the notes.

To test the opening on its own, use the [print-run notes in Russian](writing_openings/ru.txt) or the [audio-player handover in English](writing_openings/en.txt). Give one reviewer only the title and first paragraph. Can they identify the affected group, the measurement that drove the decision and the threshold it had to meet? Give a second reviewer the full report and the [scoring key](writing_openings/criteria.json). Record the two results separately. An opening can explain the numbers clearly while the rest of the report loses which alternatives the team considered.

## Recall acceptance cases

Run from the repository with the Python interpreter of a disposable virtual
environment where the current checkout has been installed normally.
`PYTHONPATH=src` alone does not supply the launcher and package metadata:

```sh
python evals/evaluate_recall.py
python evals/evaluate_recall.py --output /tmp/richi-recall-report.json
```

Each run creates and deletes its own temporary SQLite database. Every CLI invocation
passes `--db` and an empty temporary `--config` explicitly, with `RICHI_*`
environment settings cleared. User memory, configured repositories, external services,
and private evaluation snapshots are never consulted. `example.test` references
are fictional evidence and are not fetched.

The fixed synthetic cases exercise exact task identifiers, Unicode aliases,
explicit cross-project links, historical exclusions, concept ambiguity and scope,
unknown queries, and the distinction between implementation and release. The
runner also checks source provenance, knowledge/work states, serialized output
budgets, and byte equality of the main SQLite file before and after recall. It exits nonzero
when a case fails and refuses to overwrite reports.

Issue-key recognition has two datasets of its own. Each seeds a separate store
and runs through `--cases`; the default fixture and its expectations are unchanged:

```sh
python evals/evaluate_recall.py --cases evals/recall_issue_key_cases.json
python evals/evaluate_recall.py --cases evals/recall_technical_token_cases.json
```

`recall_issue_key_cases.json` records keys of several trackers (`AB#123`, `#77`,
`CU-8669abc`, `ПРОЕКТ-12`, `APP.WEB-12`, a `task:` ID) and checks exact keys,
unknown numbers of a recorded series and technical tokens inside and outside such
a series. `recall_technical_token_cases.json` records no keys: `python3.13`,
`sha256`, `fts5` and `gemma-4` must behave as ordinary words.

`recall_cases.json` contains the seeds and expectations for the default run. These are acceptance
checks, not a blind benchmark or a claim about production recall accuracy.
Historical private datasets remain outside this repository; this fixture does
not replace them or reproduce their results.

## Ranking regression gate

The `ranking` job runs on pushes and pull requests. It installs the PR base and
the tested merge commit, or the previous and current push revisions, into two
fresh environments. A new branch uses the first parent of its tip when available.
A root commit has a labelled candidate-only bootstrap with absolute checks.
If a specified base cannot be fetched or installed, the job reports an error.
The candidate's evaluator runs both installations, including when the base
predates the evaluator. Reproduce it with two normally installed checkouts and a
new report directory.

```sh
python evals/evaluate_ranking.py \
  --baseline-python /tmp/richi-base/bin/python --baseline-revision "$BASE_SHA" \
  --candidate-python /tmp/richi-candidate/bin/python --candidate-revision "$CANDIDATE_SHA" \
  --output-dir /tmp/richi-ranking-report
```

In the paired comparison, both builds run the same questions against separately
seeded, disposable stores.
The three recall fixtures cover 29 queries at a 16,000-character budget and an
explicit limit of eight. The seven shared retrieval questions and three questions
in `ranking_brief_cases.json` also run through `brief` at 4,000 and 16,000
characters with the limit omitted. The latter fixture labels a budget-sensitive
primary record, two independent preconditions, and an explicit no-match.
The shared exact-ref case also judges whether a targeted brief uses one card.

The same job runs two absolute acceptance cases against the candidate with
`richi --compact-json brief` at 8,000 characters. The glaze transfer question
requires a shelf instruction and a separate witness tile condition, each quoted
on its labelled card. The lacquer question allows a repeated label reading,
requires the register's caveat about the missing drying time, and excludes the
unconfirmed estimate. The evaluator checks the serialized compact JSON and
the reported character count. These two cases can fail with unchanged ranks.
When the baseline supports compact JSON, the report also compares the two
rankings and evidence visibility at the same budget. Moving both required
records from positions 1 and 2 to 3 and 4 fails that comparison even if their
evidence stays visible. If the baseline explicitly rejects the flag as unknown,
the report records the reason and runs the compact checks against the candidate
alone. Other errors from this capability check fail the job. The 49 comparisons above use default
pretty output.

Positive queries contribute to macro Recall@5 (fraction of required refs),
MRR@5 (reciprocal rank of the first required ref) and binary nDCG@5 (rank
discount across required refs). Negative queries have a separate abstention
count. Each query fails independently if a metric drops, a required ref leaves
the top five, the designated primary slips within that window, or an annotated
evidence phrase disappears from its card. The gate also checks the expected
no-match signal, excluded results, ambiguity, returned states, recheck flags
and the serialized character budget. Equivalent ordering among equally relevant
records is accepted. Quality and output size are reported separately.

For each arm, `output_chars` records the measured length including the final newline,
and `declared_output_chars` records the CLI's integer count. An inaccurate count
on an otherwise valid response within budget is a per-arm violation. Fixing it
is reported as a gain. Invalid JSON or output exceeding the budget stops comparison.

The report distinguishes failed candidate requirements from changes since the baseline. An ambiguity, state or no-match violation shared by both builds fails the gate with status `failed` and counts as zero regressions. A new violation also counts as a regression. Bootstrap reports have no paired changes.

GitHub Actions publishes the Markdown summary and retains `ranking.json` and
`ranking.md` as a run artifact for 90 days, including failed comparisons.
The JSON records the revisions, installed runtime identities, fixture SHA-256
hashes, returned order, available retrieval scores, judged positions, evidence
visibility and per-query changes. Both arms use the candidate's fixtures. Review
removed questions and changes to expected answers separately because these edits
affect both sides. Comparing results across runs requires matching fixture hashes
and evaluator semantics. End-task decisions and ordinary project search need a
separate blinded comparison on equal budgets.

## Semantic recall measurement

`evaluate_semantic_recall.py` ranks 177 bilingual questions over a synthetic
corpus (`semantic_recall_cases.json`) and reports hit@1, MRR, recall@8/30,
nDCG@8, no-answer false positives and the weak-candidate tier per `dev`/`holdout`
split, group and class.
It is a measurement, not an acceptance gate: lexical recall is expected to miss
paraphrase and cross-lingual questions. The fixture validator rejects
paraphrase and cross-lingual questions that share a word with their answer.

```sh
python evals/evaluate_semantic_recall.py --validate-only
python evals/evaluate_semantic_recall.py --output /tmp/richi-semantic-lexical.json
python evals/evaluate_semantic_recall.py --compare BASE.json NEW.json
```

`--case-args FILE` adds recall arguments to individual cases (for example
agent-supplied query variants). A private holdout belongs outside committed
source, for example under the git-ignored `work/`; run it with `--cases FILE
--summary-only --output FILE` so that stdout shows aggregates only.

`semantic_recall_scale_cases.json` extends the fixture to 296 entries and 241
questions with near-topic distractors (`--cases evals/semantic_recall_scale_cases.json`).
To measure semantic candidates, start a local embeddings endpoint and add
`--prepare "semantic-index build --endpoint http://127.0.0.1:1234/v1 --model MODEL"`;
reports then include `semantic_hit_at_5` and `semantic_output`.

The same isolation rules apply: a disposable database, an empty explicit config,
and cleared `RICHI_*` settings. `--compare` exits 1 when an exact, scope, state,
dense or graph question regresses. See [semantic recall evaluation](../docs/SEMANTIC_RECALL_EVAL.md)
for classes, labels, the lexical baseline and the proposed decision rule.

## Memory growth measurements

`evaluate_memory_growth.py` measures the effect of growing a synthetic corpus
through normal Richi CLI reads. Its fixture, `memory_growth_cases.json`, fixes
the corpus parameters, queries and expected useful records before measurement.
It runs separately from `evaluate_recall.py`; a growth measurement does not
replace the existing acceptance cases.

Run it with the Python interpreter of a disposable virtual environment where
the current checkout has been installed normally. Its subprocesses use `-I`
and clear inherited Python settings, so `PYTHONPATH=src` is not sufficient.

```sh
python evals/evaluate_memory_growth.py --quick --repeats 1
python evals/evaluate_memory_growth.py --repeats 3 --output /tmp/richi-memory-growth-report.json
```

Use a new `--output` path for each report: an existing file is never overwritten.
`--repeats` accepts 1–20 and defaults to 3: each normal query has one separately
reported first call, followed by N timed repeats. `--timeout` accepts a positive
finite value up to 600 seconds and defaults to 60. `--cases PATH` selects a fixture.
Use the full run to compare these independent axes:

| Axis | Full-run values | Question |
|---|---|---|
| Background current entries | 100, 1000, 10000 | How does additional current knowledge affect retrieval and diagnostic coverage? |
| Additional children with the same Jira key | 0, 10, 100 | Do competing details displace the task or its useful evidence within a fixed result limit? |
| Additional task history revisions | 0, 10, 100 | How does audit history grow when the final current content stays fixed? |

These are separate experiments, not a Cartesian product. The shared full-run
baseline is background 100 / children 0 / revisions 0, giving seven distinct
datasets. `--quick` uses baseline 8 / 0 / 0 and values background 8/24,
children 0/3/12, revisions 0/2/5: six small datasets for a smoke run, not a
measurement of the full matrix. Within each axis, keep the other dimensions
fixed and compare the same queries, limits, budgets and expectations.
With the supplied fixture, total current entries are six focal records plus
the background and additional children: the largest background dataset has
10006 entries, not 10000. The fixture has `entity: []`; entity growth is not
measured. Counts of current records and audit revisions answer different
questions; a larger SQLite file alone cannot identify the cause of a retrieval
change or attribute physical storage to one table.

Measure normal CLI output and latency at `--max-chars 16000` separately from
a diagnostic pass using `recall --expect` with `--max-chars 100000`.
The normal pass determines returned refs,
target positions, omissions and serialized output size. Diagnostic metadata
explains whether a target was filtered, not selected, or omitted by the budget;
it must not replace the normal pass's actual results or latency. Keep quality
misses visible in the report instead of changing the expected refs to fit the
observed output. In particular, a successful process exit is not a statement
that every useful record was retrieved. The broad `crowded-lexical` query has
many legitimate lexical matches: missing its designated target measures bounded
discoverability, not proof that ranking or the other returned records are wrong.

By default the runner exits 0 when its harness and invariant checks pass,
while reporting `quality_misses` separately as a count of dataset/case pairs
with unmet expectations, not a count of missing records. It exits nonzero for
execution or invariant failures. Add `--fail-on-miss` to make measured quality misses also
produce a nonzero exit. This option does not add a timing threshold or change
the expectations.

Timing covers process startup, CLI work and stdout capture. JSON parsing,
validation, corpus generation and seeding are outside that timer. The report
keeps the first call separately and individual repeat observations, their median
and nearest-rank p95. With the default three repeats, p95 is their maximum and
does not estimate a reliable latency tail. Preserve the repeat count;
do not call the first invocation a cold-cache measurement. A fresh process does
not clear filesystem or SQLite caches. Latency is descriptive and is not an
absolute CI pass/fail threshold. Punisher timing includes its database-wide
integrity check even when maintenance findings have strict project scope.

For reproducibility, the report records fixture and generated-corpus hashes,
installed module hashes, Python/platform/SQLite versions, the actual diagnostic
counters and record/history/current-summary storage statistics. It also checks
full target records, source provenance, states, output budgets and unchanged
byte digests of the database and every nonempty WAL. An absent WAL and a
zero-byte WAL are equivalent; transient SHM is excluded. The statistics reader
is explicitly closed before subsequent CLI reads and the final comparison. These checks
distinguish a valid measurement from a useful record being present in a bounded result.

Each scenario uses disposable synthetic storage with an explicit temporary
configuration and home, without inherited `RICHI_*` or `PYTHON*` settings or
agent chat, shell and profile variables. This isolation is confined to the test subprocesses; it does not switch the user's
runtime, chat binding or workspace. Production memory, private corpora and
referenced source contents are not read; fictional sources are never fetched.
The runner measures existing behavior; it neither implements archival/cleanup
nor changes production retrieval.

See [MEMORY_GROWTH.md](../docs/MEMORY_GROWTH.md) for a recorded full run, its
environment, measurements and limitations. Synthetic misses and local latency
do not establish production accuracy, saved tokens or agent decision quality.

## Retrieval tools and storage growth

After installing the candidate package in a disposable environment:

```sh
python evals/evaluate_search_storage.py --output /tmp/richi-search-storage.json
# Optional: a separate Python with tiktoken and cached o200k_base/cl100k_base encodings.
python evals/evaluate_search_storage.py --output /tmp/richi-search-storage-tokens.json \
  --tokenizer-python /path/to/tokenizer-venv/bin/python
```

`TIKTOKEN_CACHE_DIR` can point to an existing encoding cache. No tokenizer is a
runtime dependency. The experiment fails before running if the explicitly
requested tokenizer cannot initialize. Without one, token counts are unmeasured.

The runner creates only synthetic temporary stores. It compares recall plus
three individual reads with discover plus one batch fetch, checks whole-record
equality and unchanged databases, and measures local fresh-process read latency
over five alternating repetitions. Follow-up IDs are oracle-selected; this is
not a blind test of agent selection or answer quality. Token counts cover tool
text only, excluding instructions, reasoning and billing effects.

A separate graph fixture checks the rendered output cap, root retention and
edge endpoints. A growth fixture keeps 100 current cards while adding 0, 10 and
100 metadata revisions, then checks that explicit index maintenance preserves
all logical rows, rowids and recall results. Reported physical sizes distinguish
current text, history, FTS and free pages when SQLite supports `dbstat`.
Reports include runtime code hashes, raw-output hashes and coverage limitations;
they refuse to overwrite an existing output. Timing is observational, not a CI
threshold, and operating-system caches are shared between processes.

See the [2026-10-23 measured results](../docs/RETRIEVAL_STORAGE_EVAL.md), including
the deliberately incomplete graph view and the absence of disk shrink after
index maintenance.

## Artifact compression

Compare lossless codecs under Richi's production threshold (encode objects of at least 1,024 bytes only when saving at least 64 bytes and at least 2%, rounded up) across twelve synthetic report versions containing shared JSON, logs, gzip and zip archives, PNG noise, random bytes, 24 tiny files, and 12 incrementally edited Markdown reports:

```sh
python3 evals/benchmark_artifact_compression.py
```

The JSON output reports total referenced bytes, deduplicated SHA-256 bytes, stored object lengths (`stored_bytes`), filesystem block usage (`allocated_file_bytes`, summed as `st_blocks * 512` over temporary files), cold and warm version-transfer byte totals, and median CPU time (`encode_cpu_ms`, `decode_cpu_ms`) over three in-memory runs excluding file I/O and SHA-256 verification. Every compressed stream is decoded and verified byte for byte against the original. CPython 3.14+ also benchmarks `zstd-3` and `zstd-9` when `compression.zstd` is available.

On the reference macOS run, the 12 versions totaled 372 file references (7,227,025 logical bytes) and 42 unique SHA-256 objects (1,539,310 raw bytes, 1,658,880 allocated file bytes). Fourteen text objects met the savings threshold while 28 already-compressed, random, or sub-1 KiB objects remained raw. `bzip2-9` stored 546,119 bytes (688,128 allocated file bytes), compared with 620,831 stored bytes for `zlib-6`, 613,610 for `zlib-9`, and 556,031 for `xz-6`. Publishing all 12 versions through the installed CLI produced the same 546,119 stored bytes. These totals exclude SQLite metadata, directory entries, and `artifact backup` bundles; actual savings depend on file formats and how much content changes between versions.

## Task checkpoint handoff comparison

Compare three multi-session task handoff strategies across six paired synthetic stories (13 verification checks per arm) in isolated disposable SQLite stores:

```sh
python benchmarks/checkpoints/evaluate_checkpoints.py
python benchmarks/checkpoints/evaluate_checkpoints.py --output /tmp/richi-checkpoints.json --markdown-output /tmp/richi-checkpoints.md
```

Each story runs the same sequence of stage updates through three arms via real `richi --compact-json` subprocesses with user environment variables cleared:

- `task_prose_only` updates the task entry's `summary` and `decision_card` as work moves across subsystems.
- `notes_and_tags` records a separate `note` or `experiment` entry per topic with shared project and task tags.
- `checkpoints` appends topic checkpoints with `checkpoint put` and inspects handoff questions with `checkpoint check`, `checkpoint list`, `checkpoint resume`, `checkpoint diff`, `checkpoint impact` and `checkpoint report`.

The six stories test duplicate retry prevention after later topics overwrite the short task summary, version-to-version conclusion and measurement diffs while recovering a pinned `v1` artifact SHA-256 after `v2` is published, post-decision mutation of a cited `experiment` entry, parallel writers under shared tags with a stale `base` write attempt, recovery of interrupted trials with intact versus cleaned `cleanup start` scratch directories, and two-hop downstream blast-radius tracing of an invalidated foundation decision without flagging an independent topic.

On the reference run across all 6 stories (13 checks per arm), `checkpoints` passed 13/13 checks (100.0%) in 28 write calls, 8 authoring reads and 9 handoff reads, whereas `notes_and_tags` passed 2/13 checks (15.4%) in 34 write calls and `task_prose_only` passed 1/13 checks (7.7%) in 19 write calls:

| Arm | Checks passed | Handoff read calls | Handoff read bytes | Author read calls | Write CLI calls | Write input bytes | SQLite delta bytes | Read-only store intact |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `task_prose_only` | 1/13 (7.7%) | 7 | 7,210 | 10 | 19 | 8,308 | 8,192 | yes |
| `notes_and_tags` | 2/13 (15.4%) | 7 | 8,347 | 9 | 34 | 14,243 | 8,192 | yes |
| `checkpoints` | 13/13 (100.0%) | 9 | 24,368 | 8 | 28 | 13,874 | 16,384 | yes |

These deterministic CLI checks measure stored provenance, invalidation precision, and read/write byte overhead; they do not measure live model adherence or human reading speed, which require separate blind trials.

## Other experiments

| Measurement | Runner | Protocol and recorded results |
|---|---|---|
| CLI startup in release and dev mode | `evaluate_cli_startup.py` | [Paired startup comparison](../docs/CLI_STARTUP.md) |
| Compact JSON, output budgets and instruction size | `evaluate_compact_output.py` | [Compact output](../docs/COMPACT_OUTPUT.md) |
| Tool calls and visible context for complete workflows | `evaluate_agent_workflows.py` | [Agent workflows](../docs/AGENT_WORKFLOW_EVAL.md) |
| Retrieval latency, strict filters and CLI timing variability | `evaluate_indexed_filters.py`, `diagnose_cli_latency.py` | [Indexed filters](../docs/INDEXED_FILTERS_EVAL.md) |
| Storage and lookup costs of two derived index layouts | `evaluate_index_layout.py` | [Index layout comparison](../docs/INDEX_LAYOUT_EVAL.md) |

## Paired patch evaluation

Use `evals/score_context_patches.py` to compare two SWE-ContextBench v2 reports. Freeze a version-1 manifest before scoring. For each target, record the complete named fix and regression test lists. This synthetic example has one target.

```json
{
  "version": 1,
  "dataset_revision": "example-data-v1",
  "harness_revision": "example-harness-v1",
  "instance_ids": ["sample__project-1"],
  "expected_tests": {
    "sample__project-1": {
      "FAIL_TO_PASS": ["test_parser.py::test_empty"],
      "PASS_TO_PASS": ["test_parser.py::test_value"]
    }
  }
}
```

```sh
python evals/score_context_patches.py manifest.json \
  --baseline baseline-report.json --richi richi-report.json \
  --test-logs baseline-logs richi-logs
```

Each log directory contains `INSTANCE_ID/test_output.txt`. Strict scoring reads both phases and checks every expected ID against the grader's outcome. Missing the same named regression test in both phases can produce a false win. So can an inert patch when all fix tests already pass before the change. In either case strict scoring records `inconclusive_tests`, explains the evidence gap in `test_evidence_issues`, marks the pair incomplete and exits nonzero. Omitting `--test-logs` compares the reported verdicts without this verification.

A strict `resolved` verdict requires at least one named `FAIL_TO_PASS` test
to fail before the patch and every named fix test to pass afterward. Other
fix tests may have passed or skipped before the patch. For `PASS_TO_PASS`,
the upstream grader accepts a pass after the patch or an unchanged observed
status, including `FAILED` in both phases or `SKIPPED` in both phases.

When both arms reach a test verdict, strict scoring compares their BEFORE statuses for every named test. A difference leaves each individual verdict intact and makes the pair incomplete. The report lists the affected tests and both statuses in `pair_before_mismatches`.

An explicit `No patch` counts as an invalid submission. The grader also uses `Patch failed` for container and setup failures. Strict scoring reads `INSTANCE_ID/run_instance.log` for the apply exit code and `INSTANCE_ID/test_output.txt` for Git's rejection in the model patch stage. A confirmed rejected hunk or malformed patch counts as `invalid_patch`. Container launch failures with codes 125–127 count as `evaluation_error`. Ambiguous and missing receipts leave the pair incomplete.

A verified Git rejection retains its individual verdict. Its pre-application BEFORE observations must also be complete and comparable for a strict pair involving an attempted patch.

Optional `--baseline-submissions` and `--richi-submissions` take JSON arrays of submitted IDs to distinguish `missing_grade` from `unsubmitted`. Without that list an absent target has state `unknown`. All scored IDs must belong to the frozen roster. The grader's input dataset may include additional targets with no predictions. Pair counts retain the complete manifest denominator.
