# From notes to a technical document

English | [Русский](from-notes.ru.md)

## Decide what the sources establish

Read the whole brief. In conversation, people often state an idea, narrow its scope, and change their minds. Find the last agreement on each question. “Actually,” “for now,” and “if we have time” may correct a previous statement or qualify it. Keep the correction or condition when you remove the spoken aside.

Match the claim to the source. A mockup shows an intended interface. One API response records an observed case. A schema defines valid data shapes. To describe every supported case, use a contract or evidence with matching coverage. For a wording edit, preserve the author's level of certainty.

Put status in the verb. “The archive has been available since July 1” reports a release. “We aim to open the archive on July 1” gives a target. “On July 1 we will decide when to open it” dates the decision. Replacing just the verb can change what the team has promised.

## Find the structure

Pick a main claim and locate the phrase, example, or measurement that supports it. For system behavior, follow one object from input to outcome. For a plan, trace dependencies. For results, match the observation to the research question. When two sentences are joined only by “also,” check whether they answer the same question.

For a long specification, try writing the headings as questions and one sentence of answer under each. A missing transition or undefined term will show up before the style pass. Use the project's heading convention in the finished document. For a brief this can be a mental exercise.

## Turn a discussion into a plan

> “Let's make the links expire after a week. Actually, a week is just one option. What we agreed is to count how many links people open after the first week. External links only. Email and access permissions are outside this work.”

A plan that keeps the agreement:

> Count the external links people open when the links are more than seven days old. Use the count to revisit the expiry period. Seven days is one proposal. Email and access permissions are outside this work.

“Introduce a seven-day expiry after the count” invents a decision. “Assess demand for old links” loses both the population and the boundary. If the calculation depends on it, distinguish distinct links from the number of times someone opened them. Here the team asked for the link count. Verify the starting timestamp if the source leaves it open.

## Keep the unknowns that can change the work

Ask whether filling a gap differently would change someone's action. A missing attendee name may be immaterial to a protocol. Whether an email is sent when an application arrives or when it is approved changes the interface contract. Put the open question next to that transition and proceed with the supported material elsewhere.

Localize conflicting evidence. A specification promises three delivery attempts, while a trace shows two. The trace alone cannot explain the third. A report can state the requirement and the observation separately. A recovery instruction needs the actual retry behavior.

## Check the draft against the notes

Trace the most debatable sentence to the phrase or observation it came from. Check every detail you added. A lookup can establish that a record was absent at a key. Attributing its absence to deletion requires more evidence. Link data and decisions where the reader can use them to check a claim.

If one meeting discussed a future run and a completed run, tie each number to its own series. Use [Experiment designs and results](experiments.md) for the plan and report. When turning a log observation into an instruction, check the [states before and after the action](technical-docs.md).
