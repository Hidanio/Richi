---
name: engineering-writing
description: Draft, edit or compare technical prose in English or Russian. Use for plans and briefs from notes, experiment reports from measurements, requirements, API specifications and runbooks. For code, edit comments and docstrings against the implementation or contract. Compare two drafts and use the original material when checking factual accuracy.
---

# Engineering and analytical writing

English | [Русский](SKILL.ru.md)

Use the language requested for the deliverable, even if the request or the notes use another language. When editing, keep the document's language unless the author asks for a translation. Для документа на русском открой [русскую версию](SKILL.ru.md).

Start with the engineer's question. A developer reading a reference page needs to predict what a call will return under the stated conditions. An operator reading a procedure needs to choose an action and recognize its result. For these tasks, open the [technical documentation guide](references/technical-docs.md). For a plan, explain the sequence of work. For an experiment report, state the observation and how far the evidence supports it. Keep the author's format, voice, and degree of formality.

For a comment or docstring, follow the language and conventions of the surrounding codebase unless the author specifies otherwise. Go directly to [Code comments and docstrings](references/technical-docs.md#code-comments-and-docstrings).

## Start with the work the author asked for

Use the notes or task description for a draft, the passage for an edit, and both versions for a comparison. You can compare readability from the drafts alone. To verify figures or resolve factual differences, use the original material. If a missing fact determines the conclusion, ask for that fact or leave the conclusion open.

Open the linked guide for the task at hand. If only this page is visible or the relevant file cannot be opened, use the procedure here. Connect a proposal to its evidence in a brief, give the next step and its completion condition in a plan, and support a report finding with a measurement, log entry or other evidence and state how far it applies. Check a docstring's promise against what the code does at the boundary.

**Drafting from scratch.** Find the subject and the most important thing the sources establish about it. Try writing the first substantive sentence and identifying its evidence. If the team made a decision, use the agreed version. If two options are still under discussion, keep the choice open. For a transcript or mixed sources, use [From notes to a document](references/from-notes.md).

**Editing.** Read the passage with its neighboring paragraphs. Fix the obstacle at the scale where it occurs. Name the actor if the reader cannot tell who starts the job. Move a precondition next to the action it governs. A request to polish one sentence can often be satisfied without touching its neighbors. In a long draft, start where a clearer result, a labeled comparison, or an untangled condition would change what readers understand.

**Comparing drafts.** Read each as the intended audience. Mark where you had to look up a condition, return to a table, or reread a sentence. If the source is available, check each version against it. For a table, see the [worked comparison](references/evaluating-texts.md#which-draft-belongs-in-the-report). If the clearer draft lost an exception, show the sentence worth restoring.

## Write the first draft

1. **Start with the subject.** “The import stops at the first row with a missing date” gives the reader something to investigate. “Several issues were identified during the import process” postpones that information. Put the test conditions first when the result could otherwise sound like a product guarantee.
2. **Give each paragraph a question to answer.** Follow behavior with its mechanism, a decision with its reason, a finding with its measurement and limits. After moving a sentence, check what “this record” or “in that case” refers to.
3. **Match the claim to the evidence.** “We propose enabling retries” leaves a decision open. “We will enable retries” commits the team. A missing log event establishes what the log contains. A claim about what the system actually did requires evidence of that behavior.
4. **Choose a form that helps the reader.** Use a table for comparable cases, numbered steps for dependent actions, and a paragraph for two connected thoughts. Use headings that name the question or operation a reader might look up. Recheck captions and links after moving material.

When several scenarios share a table and readers could confuse their numbers, put the main finding in one sentence immediately before or after it. Name the scenario, give its key values and units, and check them against the matching row and columns. Include the period or denominator when it affects interpretation. An existing sentence that answers the question is enough.

## Edit the prose

Fix wording that could cause a reader to misread a fact or perform the wrong operation first. For a style pass, use [Editing English technical prose](references/english-editing.md). It covers buried verbs, agentless passives, ambiguous modifiers, stock phrases, and sentence rhythm.

Try crossing out the opening or closing phrase. “It is worth noting that” rarely carries the news. “On first launch” may be the only constraint on the entire paragraph. Preserve uncertainty when the source supports only a hypothesis. If a promise such as “promptly” is vague, look for a known deadline in the source. Otherwise describe the known sequence or flag the missing deadline if a launch decision depends on it.

## Choose a guide for the document

- [Long reports and documentation](references/long-documents.md) — plan the reading order, highlight a decision with its conditions, and keep measurements and sources within reach.
- [Plans, briefs, and status updates](references/plans-and-briefs.md) — describe the proposal, dependencies, and verifiable results. Distinguish a target from a commitment.
- [Experiment designs and results](references/experiments.md) — frame an open question, identify the comparison population, and bound the conclusion.
- [Requirements, instructions, and technical reference](references/technical-docs.md) — state the precondition, observable transition, failure behavior, or reason for a design choice.

## Check the meaning before delivery

Read the most consequential edit backwards against its source. Which object existed before the action? What changed? Does the evidence describe the object's behavior, a single observation, or the procedure used to check it? If the new wording allows a different action, decision, or calculation, restore the distinction.

Check numbers against units and populations, comparison signs, commands, state names, quotations, and links. Keep material exceptions next to the rule. For a count, identify the noun being counted and the property that qualified it. “Eight IDs had no match” counts unmatched IDs. “Eight orders were lost” assigns them an object type, a cause, and an outcome. Keep the source's terms when those details are unknown.

Before sending, check the language of the finished text. For a full edit, account for every source measurement, including values moved from tables into prose. For a summary, check the selected figures and any condition that changes the conclusion. If an edit changed a figure, restore the source value. If the source itself gives conflicting figures, show both and identify what needs checking.

Deliver the format requested. For a clean draft, give the text. For a comparison, align corresponding passages and explain material differences separately. To measure readability, formulaic wording, or the skill's effect, use [Comparing two drafts](references/evaluating-texts.md).
