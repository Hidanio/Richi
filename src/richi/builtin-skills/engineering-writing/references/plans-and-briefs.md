# Plans, briefs, and status updates

English | [Русский](plans-and-briefs.ru.md)

## Open a brief with the work

An introductory brief answers “What are we proposing, and why?” A decision brief answers “What do we still have to choose, and how do the options differ?” Infer the purpose from the request. A short project description often needs just the change, its basis, and a material limit on scope. Only name an approver if that role is established.

Find the concrete operation in the notes. “Improve search” names a topic. “Enter last year's part number to open the current product page” can anchor an opening paragraph. Use a role name when roles change the scenario. One request for a feature establishes that the need exists. More evidence is needed to describe how widespread it is.

**Request.** “Write a short brief. Support had 12 inquiries about retired part numbers in one month. We propose letting people find products by their former number. The first release covers only pairs listed by the supplier.”

**Brief**

> We propose adding lookup by retired part number to the catalog. In one month, support received 12 inquiries about former numbers. The first release will find a product when the supplier lists both its old and current numbers.

The inquiries describe the starting point. A claim about support hours saved would require additional evidence. For an open choice, compare the options on the same relevant dimension. If one approach needs manual matching and the other depends on supplier updates, name those consequences. Drop “both options have pros and cons.” If the team has already chosen, state its decision and reason. Attribute a recommendation to the author only when the source includes one or the author asked you to develop it.

## Build a plan around dependencies

For each action, identify the result the next step requires. “Agree on field names with the consuming teams” is more useful than “work on the new format” when implementation actually requires agreed names. Where the team is still exploring, keep investigation as the deliverable. Check whether a decision or implementation was promised.

Order dependent actions. Put parallel work at the point where it can start. Preserve prerequisites as states. “For an approved application” allows work to begin on an existing approval. Rewriting it as “approve the application” assigns a new action.

Suppose a format change involves a sample export, a field description, and a cutover. Both consumers must confirm they can read the sample. Documentation can proceed while they check.

> Produce a sample export. While the two consumers check that they can read it, document the new fields. Switch formats once both consumers confirm they can read the sample.

“After sending the sample” moves the cutover earlier. For a stage with cancellation or retries, check the state before the critical action, after it, and when someone repeats an already completed step. Place each acceptance criterion beside the step it verifies. Keep criterion IDs referenced by the specification.

Use the present tense for behavior that already works. Mark a future change as proposed or agreed according to its status. Put deferred scope where readers might otherwise expect it in the first release.

## Report status against the last agreement

Give the as-of date, what changed since the last agreement, the evidence, and the event the forecast depends on. “We can spend up to one week” sets a budget. A start date or promised delivery date requires a separate commitment.

> As of May 12, one of the two consumers has confirmed the sample. The other promised to respond on May 13. The agreed release date is May 15.

If May 15 was a target, call it a target. If a date has moved, identify what moved and give both dates. Describe a risk of delay through the event that could cause it.

If a step is an experiment, put the timed operation, comparison, and interpretation rule in the [experiment protocol](experiments.md). Keep the dependency on its outcome in the plan. For a contract change, define an [observable acceptance criterion](technical-docs.md) so agreeing on a format and demonstrating that a client can read it can be checked separately.
