# Experiment designs and results

English | [Русский](experiments.ru.md)

## Before the run

Ask a question that still makes sense if the candidate is slower or gives the same result. “How many minutes will this save?” presumes a gain. “How does waiting time compare with the current mode?” leaves the outcome open. Attach any pilot result to the load or stage at which it was observed.

Describe the material difference between variants. In a product test, specify who gets assigned, who sees the change, and whose outcomes count when those groups differ. For a benchmark, record the configuration, inputs, and operating conditions that can affect interpretation. Use the future tense for work that is still planned.

Give a behavioral example when it makes the check executable. If the last decision wins, “approve, then revoke” closes access and the reverse order opens it. For two independent conditions, choose cases where only one holds. Derive the expected behavior from the known contract.

Connect the metric to the claim. Clicking Save, receiving a successful response, and reopening the saved document are three observations. If instrumentation records only clicks, report clicks. For a proportion, give the counted event, denominator, and window. For a duration, identify the mean, median, or percentile. Include stopping and decision rules the team agreed on. Label a suggested threshold as proposed.

> We will test whether a sample listing helps new accounts publish their first listing. We will randomly assign new accounts to two groups. One group will see the sample and the other will see the existing form. In each group we will count the share of all assigned accounts that publish their first listing within 24 hours of assignment.

Restricting the count to accounts that opened the form changes the denominator. The setup also says nothing about the minimum effect that would justify rollout. If the requested output is a rollout recommendation, identify the missing criterion.

## After the run

In the first paragraph, give the answer, size of the difference, and conditions under which it was observed. If the report covers several builds or stages, name both variants and the measured operation at the first number. “With a warm cache, searches took 44 ms with the new index and 50 ms with the existing index” can be checked against a table.

Keep each percentage with the group it describes. If 20% of accounts entered an experiment, report that coverage. To say how many received the new feature, you also need the split between groups.

Keep the underlying values in comparisons. Use percentage points for differences between proportions and percent for relative change. When an uncertainty interval is available, compare the quantity the protocol specified with the agreed threshold.

> Within 24 hours, 45 of 250 accounts assigned the sample published a first listing (18%), compared with 36 of 240 assigned the existing form (15%). The observed share was 3 percentage points higher in the sample group.

This calculation requires counts of distinct accounts with a first publication. A count of all listing submissions could include several from the same account. “3% more listings” changes both the unit of observation and the kind of difference. The two proportions alone cannot establish that the rollout criterion was met.

Place the cost of a gain next to it. If a faster report excludes some records, state the coverage of each variant. Keep a warm-cache condition by the first result and link the supporting protocol or table near the measurement.

## Connect a technical trial to its report

Identify what must produce the same result, what may change, and exactly what the timer covers. Consider a team that has already agreed on a 10% threshold.

**Plan.** Run the new and current decoders on the same machine and the same 120 PNG files. Load the input bytes into memory before starting the timer. For each file, time the decoder call until it returns a raster and compare the two rasters pixel by pixel. The new decoder passes if its median decoding time is at least 10% lower and all 120 rasters match.

**Result.** Across 120 PNG files, median decoding time was 36 ms for the new decoder and 42 ms for the current one, about 14% below the baseline. All 120 rasters matched pixel for pixel. Both trial criteria were met. The timer excluded reading the files from disk.

When shortening the result, preserve the median, the operation, and its boundaries. “Images open 14% faster” extends the result to file reads and display. Passing the test also leaves the team's actual adoption decision open.

## State what the design can establish

Choose a verb the method supports. A rise after a change establishes sequence. Attributing the rise to the change requires evidence that distinguishes it from other explanations. In an observational comparison, check for relevant changes in period, audience, or instrumentation. Include the qualifications that could change the decision.

“These numbers cannot establish battery use” limits inference. “We did not measure battery use” describes the procedure and needs evidence about that procedure. A result compatible with an increase or a decrease also leaves the direction open. Date the snapshot and state whether data are complete for a running test.

Lead an analytical note with the finding that motivated the analysis. If the body explains the calculation, the opening can give the observation and its material limit. Identify what the data support doing next, or the check that could distinguish the remaining explanations. Return to the original hypothesis and decision rule. Keep an explanation developed after seeing the results as a hypothesis for another run.

## Reconcile planned, processed, and analyzed cases

Suppose a converter was scheduled to handle 120 layouts. It returned timings for 114 and failed for six. Report the median among the 114 successful conversions and separately report six failures out of 120 attempts. Assigning zero time to failed runs would improve the apparent timing. If a result is missing and its cause is unknown, record the missing result.

Read only the title and first paragraph. What decision would you take, and under which conditions? Move “on the cold-cache bench” or “among new accounts” into the opening when a reader would otherwise have to find it in Methods.

Check the baseline, unit, and phase across summary, table, and chart caption. Resource use after release may differ from peak usage during allocation. Describe the steps actually performed, and put deviations from the [work plan](plans-and-briefs.md) where they affect interpretation. Before a finding becomes reference documentation, check when it can be generalized into a [contract](technical-docs.md).
