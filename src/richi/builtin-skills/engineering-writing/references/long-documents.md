# Long reports and documentation

English | [Русский](long-documents.ru.md)

Read the whole page, including its tables, captions, and appendices. A search extract can miss the exception or a decision recorded further down. For a shared knowledge base, record the page revision and the date of the events it describes. Today's edit date says little about the current state of the system.

## Choose where the reader enters

Picture what someone is doing when they open the document. For a rollout decision, lead with the decision, the observation that drove it, and any uncertainty that could change it. For someone connecting a client, start with their task and its prerequisites. In an architecture explanation, trace a familiar operation. Before explaining the queue, for example, show when a caller receives confirmation and when the record becomes readable.

If a decision applies only on one date, in one environment, or for one group, put that limit in the first sentence when it affects what the reader should do. Introduce build IDs and detailed schedules where the runs are compared.

When the team is choosing what to investigate next, open with the action, the measurement that warrants it, and the population it covers. If different columns point to different leaders, explain the choice beside the table. One stage might hold up more requests, while another adds more time whenever it holds one up. Give their contributions to average wait across all observations so the reader can see which to investigate first.

Keep a qualification with the figure whose meaning it changes. If more calls failed early, a shorter wait alone cannot establish a speedup. When reported contributions share a denominator and should add up to the total, sum them in the same units. If the displayed precision gives a different total, show the discrepancy. Attribute a cause only when the evidence establishes it.

## Give each section a job

Before moving paragraphs, locate the decision, its evidence, the conditions needed to reproduce it, the exceptions, and the open questions. Arrange them in an order that answers the reader's questions. A timeline may suit an incident review. A wiki page built from successive updates may read better with the dates attached to individual observations.

Read just the headings. An on-call engineer looking for the reason the trial stopped can start at “Why we stopped the small-request trial.” A developer who needs the steps can start at “How to reproduce the discrepancy on small requests.” If both sections are called “Additional results,” readers have to search the text. Include a date or version when it distinguishes two similar trials.

## Highlight the thought someone will look for

Bold the short passage that answers the reader's question, including any condition needed to use it. **After a timeout, wait 30 seconds before retrying.** A bare **30 seconds** could be mistaken for the timeout duration. For a proportion, keep what was counted and among which cases. For a forecast, keep its “if.” For a proposal, keep the verb that marks it as open. Scan the headings and bold text together. Where a heading or table already makes the point clear, plain type is enough.

## Keep the evidence with the decision

Find the answers to three questions in the original. What changed in the implementation? What did users experience end to end? Why did the team choose this action? Match each material claim to its measurement conditions, both groups' values, the difference, and its source when supplied. Keep counterevidence. Both a latency gain and a recurring failure can explain a decision to defer release.

Read the decision section on its own. If the source reports end-to-end latency, keep the observed change, the comparison baseline, and any limit on attribution here. If a repeat signal determined the decision, show both windows' value pairs and the shared denominator if known. A total hides recurrence. A combined sample size does not establish the size of either group.

Keep a comparison table where people need to look up results. Check each moved row and column for the operation, workload, unit, control, candidate, difference, and link to the measurement. Distinguish bench runs from production traffic, handler time from client latency, and allocation count from bytes allocated. When splitting a table, account for each row that could affect a decision. A heading labeled “Resources” or a dashboard link alone cannot recover a missing CPU measurement.

When a measurement table appears in both versions, compare the values for each group and window. Save each table in full in its own UTF-8 file. For plain Markdown pipe tables, run the [cell comparison](../scripts/compare_tables.py) from the skill directory. For example, with two windows per group:

```sh
python3 scripts/compare_tables.py before.md after.md --key 'Group' --key 'Window' --value 'p95 (ms)' --value 'p99 (ms)'
```

Rows and columns can change order. Exit code 0 means the selected cells match, 1 reports differences, and 2 means the comparison could not run. The script compares cell text, so a change in number formatting also appears in the output. Include units in the selected heading or value. If the table became prose, the groups were renamed, or the script is unavailable, check each measurement against its original group by hand.

## Keep qualifications attached

Put the timed boundaries of a benchmark where the gain appears. If a later run explained a failure for a subset of requests, keep that subset and run distinct. Moving all qualifications to a generic risks section can leave the result claiming more than the test established.

Keep explanations and small tables that already work. On a reference page, put operational details beside the parameter, step, or state they govern. A report can move a long measurement series to the protocol if the significant findings remain accessible. Check links after moving tables, especially when wiki export changes columns, anchors, or chart captions.

## Read the finished page two ways

Read just the title and opening. Can you restate the decision or purpose and its limits? Then enter directly at a technical section. Are the labels clear enough to identify the inputs and perform the check? Add a few words to a caption if a reader would otherwise have to search backwards.

When comparing drafts, show both full texts and align equivalent questions. Open the artifact in the form the reader will receive. Follow a table link to its actual destination, including panel, period, and variants. Use a direct link in a cell if people will copy fragments into a wiki. If authentication interrupts the check, say exactly how far the link took you.
