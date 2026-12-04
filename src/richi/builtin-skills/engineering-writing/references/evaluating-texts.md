# Comparing two drafts

English | [Русский](evaluating-texts.ru.md)

Use the same source revision for both drafts. Record the genre, intended reader, and task the reader opens the document to perform. Save both versions before scoring.

## Can the reader answer the question?

Write questions from the source before looking at the drafts. For a report, ask about the release decision, the size of the observed effect, and a reason it cannot be attributed to the change. For instructions, give an action and ask how the reader will recognize success or failure. Record the correct answer, any required qualification, and where the reader should start.

For an editorial check, first open only the named section. Count an answer as correct when it has all required parts for the right conditions. Then check the full document and tables. Distinguish information that vanished from information that now requires a lookup. List new errors separately. A reversed sign, missing unit, or unsupported causal claim can change the decision even when most questions are answered correctly.

For a reader study, give intended readers the same tasks. Ask them to answer, point to the evidence, and explain the conclusion in their own words. Report correct answers out of all attempts. Report median time for correct answers alongside errors and incomplete attempts. Give each reader only one version of each document for the comprehension task. Rotate versions and order across readers and documents to reduce recall and order effects.

### Which draft belongs in the report?

A team is testing a new build of its suggestion service. The reader wants to know how response times changed across all requests in the benchmark.

| Build | Requests | p95 (ms) | p99 (ms) |
|---|---|---:|---:|
| Previous | All | 90 | 150 |
| New | All | 84 | 142 |
| New | Warm cache only | 48 | 66 |

**First draft.** “The new build responded faster in the benchmark.” It reads easily, but the reader has to go back to the table to find the size of the change.

**Second draft.** “Across all requests, the new build had a p95 of 48 ms and a p99 of 66 ms.” Both figures exist in the table. They come from the warm-cache row. A reader who remembers both numbers exactly will still give the wrong answer.

**For the report.** “Across all benchmark requests, p95 response time fell from 90 to 84 ms in the new build, and p99 fell from 150 to 142 ms.” The reader can check both pairs against the two “All” rows. Save the warm-cache row for a question about cache performance.

## Where does the prose sound formulaic?

Pair passages that do the same work, hide their origin, and vary their order. Ask which paragraph was easier or more pleasant to read. Allow ties and different preferences for different paragraphs. Ask readers to mark the phrase where they stumbled and explain why. Report wins, ties, losses, and the number of readers and passages.

For an editorial judgment, underline a phrase and try removing it. Did a fact, transition, qualification, or part of the author's voice disappear? Identify the specific obstacle, such as an introduction that merely promises importance, a repeated conclusion, or an unclear actor. To compare frequency, annotate equivalent prose with the same criteria. Show examples, counts, and the amount of prose examined. If two editors disagree, record their independent judgments before discussing them.

## Which checks can run automatically?

A first pass might measure mean sentence length, median paragraph length, and repeated phrases. Use the same boundaries and segmentation for both drafts. Measure sentence length in continuous prose. Test the findability of tables, code, headings, and link labels separately. Check how the counter handles decimals, abbreviations, and names such as p95.

Look at the sentences behind the signals. Repeating a unit can help readers compare results. Repeating a heading in an opening sentence may add nothing. Show the difference in the author's material. A shorter sentence count or lower average length alone cannot establish that people understood the document better. Report which properties still require readers.

## Does the skill make a difference?

Use fresh materials that have never been worked through for this comparison. Give both runs the same source, model, task, and budget. Enable the skill in one run and use the ordinary prompt in the other. Hide their origin from evaluators. Report results by document and genre. For small samples show counts and concrete differences. Label a version revised after author feedback separately from the first attempts.
