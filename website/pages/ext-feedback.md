---
title: feedback
head_title: feedback · ragbits v2 extensions
eyebrow: Extension
lede: Thumbs up or down on one reply, with an optional reason and note, stored with the conversation and passed on to wherever your team reads them.
meta:
  - Package <code>rb2-feedback</code>
  - Shows up in the chat and the console
---

## Use case {#use-case}

**Thumbs, reasons, and where they go.** When an answer misses, the person who asked should be able to say why in two clicks, and the team lead should see it the same day.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With feedback on, every reply has thumbs under it. A thumbs-down asks for a reason and a note. Each rating (one person's thumb on one reply) is stored, shown again when the conversation is reopened, and handed to a function of yours that can post it to Slack, open a ticket or write a log line.

## Set it up {#set-it-up}

```bash
uv add rb2-feedback
```

Feedback works as soon as it is installed: the thumbs appear and ratings are stored. List it in `app.configure([...])` only to change that, here to add a sink.

A sink is an async function called after a rating is stored. It receives the request (the conversation and message ids, the rating, the reason and the note) and the principal, which is the signed-in person. The example app logs each one:

```python title="server.py"
import logging
from typing import Any

from rb2.feedback import FeedbackRequest, feedback

logger = logging.getLogger("extension_tour")


async def log_feedback(request: FeedbackRequest, principal: Any) -> None:
    logger.info("feedback %s on %s: %s %s", request.rating, request.message_id, request.category, request.comment or "")


app.configure(
    [
        feedback(sinks=[log_feedback]),
    ]
)
```

To offer only one of the thumbs, pass `config`. It is merged over the defaults, so you state only what changes:

```python title="server.py"
feedback(sinks=[log_feedback], config={"like": {"enabled": False}})  # thumbs-down only
```

The agent function needs no change. Ratings never reach the model.

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/feedback-reason.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/feedback-reason.webp" width="1600" height="950" loading="lazy" alt="A thumbs-down on an answer opens reasons (Incorrect, Incomplete, Unsafe, Unhelpful, Too slow, Other) and a note."></a><a href="assets/tour/reports-console.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/reports-console.webp" width="1600" height="950" loading="lazy" alt="The console's Reports page listing the thumbs-down with its note."></a><figcaption>The reason picker under a reply, and Console → <i>Reports</i>, where ratings and bug reports land together.</figcaption></figure>

- **In the chat:** thumbs under each reply. A thumbs-down opens the reasons (Incorrect, Incomplete, Unsafe, Unhelpful, Too slow, Other) and a note. Pressing a lit thumb again takes the rating back.
- **On reload:** the thumbs a person already gave stay lit. Only the conversation's owner rates: someone it was shared with sees no thumbs and none of the owner's ratings.
- **In the console:** the Reports page lists every rating with its reason and note, next to the bug reports.

## Options {#options}

<div class="table"><table>
<thead><tr><th>Option</th><th>Default</th><th>What it does</th></tr></thead>
<tbody>
<tr><td><code>sinks</code></td><td><code>()</code></td><td>Async functions <code>(request, principal)</code> called in order after each rating is stored. With none, ratings are only stored.</td></tr>
<tr><td><code>config</code></td><td><code>None</code></td><td class="wrap-code">Overrides merged one level deep over the defaults, in which <code>like.enabled</code> and <code>dislike.enabled</code> are both <code>True</code>. Set one to <code>False</code> to drop that thumb. The result is served in the public <code>/api/config</code>, so never put a secret in it.</td></tr>
</tbody></table></div>

The reasons are fixed in the package: `incorrect`, `incomplete`, `unsafe`, `unhelpful`, `slow` and `other`. A note holds up to 4,000 characters. The extension reads no environment variables of its own.

## How it works {#how-it-works}

- **Storage.** One row per tenant, conversation and message in the app's own database: the rating, the reason, the note and who gave it. Rating the same reply again overwrites the row, and taking the thumb back deletes it.
- **Routes.** `POST /api/feedback` records a rating and `DELETE /api/feedback` removes it. The person comes from the sign-in, never from the request body, and a conversation that is not the caller's answers 404.
- **Reading a conversation.** A read hook adds the owner's ratings to the conversation when it is loaded, keyed by message id. That is what lights the thumbs again.
- **Not part of the turn.** The extension adds no tools, instructions or context. It acts only after a reply is on screen.
- **Sinks.** They run in a background task once the row is written, so the person never waits on your Slack call. A sink that raises is logged and the next one still runs: the rating is already stored. A sink hears every write, so a thumbs-down followed by a saved reason can reach it twice.
- **Erasure.** Deleting a conversation keeps its ratings for the team's totals but removes the note and the person from each: what is left is a thumb and a reason. Erasing a tenant deletes every row.
- **When it is off.** `RAGBITS_DISABLE_EXTENSIONS=feedback`, or `disabled("feedback")` in the list, removes the routes and the thumbs. Wrap the entry in `behind_feature_flag(...)` to let an operator switch it at runtime from the console's Plugins page.

## Related {#related}

- [bugreports](ext-bugreports.html): a written report about the app or a conversation, rather than a thumb on one reply.
- [annotations](ext-annotations.html): labels your code puts on every turn, rather than ones a person gives.
- [analytics](ext-analytics.html): what came in over a period, and what it cost.
- [Evaluation](evaluation.html): measuring an agent on recorded conversations.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-feedback`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-feedback), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
