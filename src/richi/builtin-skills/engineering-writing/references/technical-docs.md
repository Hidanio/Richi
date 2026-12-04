# Requirements, reference pages, and instructions

English | [Русский](technical-docs.ru.md)

## Requirements and acceptance criteria

Name the actor, the eligible starting state, the action, and its observable effect. Identify the object precisely. A collection, an item in it, and its on-screen representation can behave differently. Specify the button, command, or API when that method is part of the requirement. A mockup for one role seldom defines a neighboring role's permissions.

Test the wording against two nearby cases. Suppose a requirement says, “After the period closes, the author can correct a comment. The amount stays the same.” It names the field the author can edit and the value the edit must preserve. “The author can correct a closed report” leaves both details open. For acceptance, check whether the comment changed and whether the amount was preserved. A storage mechanism is an implementation choice unless the requirement prescribes one.

When shortening, preserve negation, the scope of “only” and “except,” units, time zones, and comparison operators. For “strictly before March 10,” test an item dated March 10. If the two drafts put it in different sets, restore the original boundary. Passing an acceptance check establishes the specified behavior. Evidence about whether it solves the original problem is a separate matter.

## Code comments and docstrings

<!-- topic: code-comments -->

Read the surrounding code and the relevant test or contract. An inline comment earns its place when it explains a constraint a maintainer might accidentally break. Put it beside the affected line. If it only narrates the next statement, omit it. Preserve directives used by compilers, linters and generators when editing prose.

Suppose a failed batch must be read again from the same cursor. A comment saying “Update the cursor” repeats the call below it. Explain why the write comes first.

```python
write_batch(records)
# A failed write must leave the cursor in place so the next run reads this batch again.
save_cursor(next_cursor)
```

In a public docstring, give callers the behavior they need to use the API. Include a boundary, unit, side effect or failure mode when it changes how they should call it. Check each promise against the implementation or tests.

**Request.** “Edit the docstring `Return records after after_id`. The function returns the rows from this query.”

```sql
SELECT id, created_at FROM records WHERE id > :after_id ORDER BY id ASC;
```

The filter establishes which records qualify. The sort clause establishes their order. The docstring can state both in one sentence.

```python
"""Return records with IDs greater than after_id, in ascending ID order."""
```

## Reference pages and mechanisms

Start where a reader looks for a particular answer. For a parameter, give its exact name, permitted values, behavior when omitted, and any material exception. Put the version beside a difference in behavior. Add a minimal example if it settles an ambiguity and verify its names and result against the contract.

> Omit `locale` to use the profile language. The server returns `400` for an unsupported value.

The two documented cases leave empty strings unspecified. Check the schema or tests before adding that example. For an asynchronous API, specify what the first response confirms, where the final result appears, and how to recognize success and rejection. Polling intervals and retry safety each need supporting evidence.

To explain a mechanism, trace one case from cause to observable effect. “The application sends a request. The gateway stores the response for one minute. During that minute, subsequent requests with the same key receive the stored response.” Calling this application caching would move ownership to a different component.

At an integration boundary, identify who assigns the ID, which event confirms a state change, and on which side the new state is visible. A partner can acknowledge receipt of an application before approving it. Use both contract terms if they describe different events. A state-mapping table helps when the two systems use different sets of statuses. One transition usually fits in a sentence.

## Procedures and errors

State where the reader can start. Lead each step with an action they can take. If the next action depends on the previous outcome, give the visible signal to wait for. Number steps when their order matters. Group independent settings where readers will look for them. Call a procedure verified only if someone actually ran it. Check what happens when the same step runs twice before telling someone to retry. Match labels to the interface and commands to the supported version.

Suppose an editor accepts PNG and JPEG files. A user selects an unsupported format. The editor rejects the image and keeps the caption. The message can tell the user what to do next.

> This image format could not be added. Your caption is still in the editor. Choose a PNG or JPEG file.

“Try again” would repeat the same operation on the same file. If all the evidence gives you is an error code, keep the cause open and avoid promising a successful retry.

## Architecture decisions and long specifications

Give the decision's status and the constraint that forced a choice. Compare real options on consequences that matter in this project. Replace “flexible,” “robust,” or “optimal” with an operational or design difference. State the cost the team accepted and any agreed trigger for revisiting the decision.

> Convert temperatures to Celsius at ingestion. This lets us compare readings across sensors, including models whose firmware cannot be updated. To investigate disputed readings, also retain the original value and unit.

“Also” matters here. A normalized value alone cannot reconstruct exactly what the sensor sent. Introduce terms and relationships before readers need them. When several authors edit a specification, resolve disagreements about the contract before polishing sentences. Predict the result of a boundary case using only the document. If two incompatible outcomes fit, narrow the condition or record the open question.

## Changes to an existing system

Trace a change from the contract to a working example. What does the caller see? From which version? What happens with the old call? Check the parameter reference, usage example, and migration instructions. If pages include a shared fragment, edit its source. Give links names that describe what a reader will find, such as “Migrate saved filters.”

> Starting in version 4, set the delay in milliseconds with `delay_ms`. Existing configurations that use `delay` still express the duration in seconds. To keep a two-second delay, replace `delay: 2` with `delay_ms: 2000`. Remove the old setting when you switch. The tool rejects configurations that specify both parameters.

“Rename the setting” loses the unit conversion. “Update every configuration” invents a migration deadline. Keep the compatibility condition in the example, even when the prose already explains it. For a future migration, describe the sequence and cutover condition in the [work plan](plans-and-briefs.md).

Take one task through its first verifiable result in a short tutorial. For a runbook, give operators the signals that identify the relevant case. Tie an incident recovery explanation to the investigation. When all the log establishes is which action restored operation, report what that action achieved in that case. For API reference, cite the schema that defines the field list and explain behavior that the types alone leave unclear.
