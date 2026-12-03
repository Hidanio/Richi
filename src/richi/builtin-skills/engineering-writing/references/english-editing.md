# Editing English technical prose

For Russian documents, see [Editing Russian technical prose](russian-editing.md).

Start where a reader could misunderstand the system or the strength of the author's claim. Read that sentence and the next one together. A phrase that sounds awkward may be carrying the only condition on a result.

## Find the action and its owner

In “On login, execution of profile retrieval is initiated by the client,” the action is easy to miss. If the client owns the operation, write “The client fetches the profile on login.” If the evidence establishes only when the profile appears, “The profile loads on login” preserves that limit. Naming a server here would introduce a design decision.

Unpack noun strings from the right. “Configuration read error handling order change” might describe reordering two checks or changing how a program handles a failed read. Name the checks if the source identifies them. Preserve the exact spelling of a command or setting even when its official name is long.

Choose a verb with the right endpoint. A client can start sending a file, finish sending it, or receive confirmation that the server stored it. Pick the last event the source actually confirms. In an instruction, give the reader the action they can take. In a result, passive voice can be the clearest choice when the actor is unknown or irrelevant.

## Find what the modifier applies to

| Wording to check | Reader's question | Edit if the source supports it |
|---|---|---|
| “The service notifies the client after updating its settings.” | Whose settings change? | “After the service updates the client’s settings, it notifies the client.” |
| “The worker only retries timed-out requests.” | Does it retry only those requests, or is retrying its only action? | For the first meaning, write “The worker retries only requests that timed out.” |
| “Processing can continue after an error.” | Does it resume automatically or can the user choose to continue? | “After an error, the user can resume processing” if the user decides. |
| “The check takes five minutes.” | Is that one run, an upper bound, or a schedule? | “In the trial run, the check took five minutes.” Describe a five-minute polling interval separately. |

Two accurate sentences can imply the wrong order. “Upload the profile. The policy then takes effect” leaves open whether the upload must finish. State “The policy takes effect when the upload finishes” if completion is the trigger.

## Cut a stock phrase without cutting its evidence

- **An opening that announces the news.** Read past “It is important to highlight that.” Keep “according to the team's estimate” when it distinguishes a forecast from a promise.
- **An abstract benefit.** Replace “enhances the user experience” with the observable change, such as “The error message now identifies the row.” A claim about faster repairs needs its own evidence.
- **An unsupported intensifier.** Replace “substantially improved throughput” with the measured values and workload. Use “statistically significant” only when the analysis supports that meaning.
- **A conclusion that echoes the preceding line.** After “The editor marks duplicates,” another sentence saying duplicates are now visible adds little. Keep “Both rows still appear in the export” if it identifies a boundary.
- **Synonyms that imply new objects.** Use the product's term consistently. If “request” becomes “ticket” at a real state transition, explain where that happens.
- **A vague verb.** “Leverage version history” could mean viewing, restoring, or comparing versions. Name the available operation. Check that the product supports it.

## Read the paragraph as a whole

Suppose the notes say the editor builds an index in the background on first open, editing works immediately, and search covers only indexed chapters. “The editor runs in the background. Search and editing are already available” assigns the background work to the entire application and hides the limit on search. A reader can act on this version:

> The first time you open the book, the editor builds a search index in the background. You can edit immediately. Until indexing finishes, search finds matches only in chapters already indexed.

Read the paragraph aloud. Split where the action or conclusion changes. Join short sentences when the second loses its condition on its own. Parallel phrasing helps compare table rows. In prose, repeated promises to “explore” a topic can often be replaced with the concrete finding from later in the paragraph.

For a light edit, stop once the obstacle is gone. Keep a useful repetition, a long but clear sentence, or the author's “we.” If two verbs still describe different system states, consult [Requirements and technical reference](technical-docs.md). If “proved” or “made faster” remains in doubt, check the [measurement boundary](experiments.md).
