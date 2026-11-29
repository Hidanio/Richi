# Follow-ups

English | [Русский](PROJECT_FOLLOW_UPS.ru.md)

Design proposal. The Russian section name is **Продолжения**.

A team can finish a task and still have a good reason to try another experiment. The project's **Follow-ups** section would keep that next step together with the observation that prompted it.

## What to record

| Card field | Content |
| --- | --- |
| Next step | One question someone can test or one action with an observable result. |
| Origin | The observation and a link to the task, experiment, decision, pull request or message that records it. The source task also lists the follow-ups that grew out of it. |
| Track | Optional. A continuing area of work, such as search quality. One observation can lead to follow-ups in different tracks. |
| Outcome | When someone picks up the work, link the new or existing task. When it ends, link the result or record why the team decided to stop. |

**Add follow-up** on a task would fill in the source link. The author could then write a sentence about what to try and why. When creating a follow-up from the project, the author could cite a message directly and attach an external issue later.

The project would show open follow-ups first. A team member could pick one up, defer it until a stated condition is met, or close it with an outcome. Closing the source task would preserve its open follow-ups. A track would bring related steps together across several rounds of work.

## Motivation

- **Search.** The merged PR reports a lexical retrieval improvement on its public test set and leaves peak query memory and semantic search latency on larger stores open for measurement. A future benchmark could point directly to that observation. [PR #43](https://github.com/Hidanio/Richi/pull/43)
- **Briefs and plans.** The merged PR asks for a check, its trigger and the expected result. The authors identified adding a historical example to a brief as a separate experiment. Both pieces of work belong together, each with its own result. [PR #42](https://github.com/Hidanio/Richi/pull/42)
- **Tracks.** An open PR already describes standalone tasks, explicit track membership and shared experiments. The track tells the reader where a follow-up belongs. The source link explains why it exists. [PR #14](https://github.com/Hidanio/Richi/pull/14)

## Checking a first version

Suppose a team finishes a synthetic task called “Open the catalogue faster.” Its experiment measured repeat opens. From the result, create the follow-up “Measure the first open after a restart,” then close the source task.

1. The project shows the open follow-up. Someone opening it can find the original measurement and see why another one is needed.
2. The closed task shows the measurement it prompted. A second follow-up can be recorded independently.
3. If someone is already measuring first opens in another task, link that task. The same chain can later take a reader from the first observation to the new result.
4. If the team defers the benchmark until it has a larger catalogue, the follow-up displays that condition.
