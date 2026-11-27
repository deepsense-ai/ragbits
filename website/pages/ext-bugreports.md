---
title: bugreports
head_title: bugreports · ragbits v2 extensions
eyebrow: Extension
lede: Bug reports and ideas filed from the chat: stored as a record, sharing only the turns the filer chose, and handed to your tracker.
meta:
  - Package <code>rb2-bugreports</code>
  - Shows up in the chat and the console
---

## Use case {#use-case}

**Report a problem with the turns that show it.** Someone on the support team spots a wrong price in an answer. The report should carry the exact turns that show it, and only those, with that person's consent.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With bugreports on, the chat has a <i>Report</i> button. The filer (the person sending the report) describes the problem, ticks the turns to include and confirms a consent line you word. The report is stored, and from there it can be opened as a GitHub issue and posted to Slack.

## Set it up {#set-it-up}

```bash
uv add rb2-bugreports
```

Bug reports work as soon as the package is installed: the button appears, reports are stored and the console lists them. List it in `app.configure([...])` only to change the wording or to send reports somewhere else.

The example app sets the consent line, the sentence the filer ticks before any turn is shared:

```python title="server.py"
from rb2.bugreports import bugreports

app.configure(
    [
        bugreports(consent_label="This conversation contains no customer passwords or card numbers."),
    ]
)
```

A delivery is an outlet a stored report is handed to. Two that ship open a GitHub issue and post to a Slack channel. Each takes its token as an async function, so a rotating token is fetched fresh for every report, and an optional function that turns a conversation id into a link a person can open:

```python title="server.py"
import os

from rb2.bugreports import GitHubIssue, SlackMessage, bugreports


async def github_token() -> str | None:
    return os.environ.get("GITHUB_TOKEN")


async def slack_token() -> str | None:
    return os.environ.get("SLACK_BOT_TOKEN")


def url_of(conversation_id: str) -> str: ...  # the address your own UI opens that conversation at


bugreports(
    consent_label="This conversation contains no customer passwords or card numbers.",
    deliveries=[  # each report is handed to these, in order
        GitHubIssue("acme/helpdesk", token=github_token, conversation_url=url_of),
        SlackMessage("#helpdesk-bugs", token=slack_token, conversation_url=url_of),
    ],
)
```

The agent function needs no change.

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/bugreports-form.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/bugreports-form.webp" width="1600" height="950" loading="lazy" alt="The Report a bug or share feedback panel: Bug or Feedback, a description, the selected turn that reviewers will receive, and a consent checkbox."></a><figcaption>The filer picks the turns to include and confirms the consent line. Deliveries never see more than that.</figcaption></figure>

- **In the chat header:** a <i>Report</i> button. In a conversation it first asks which messages to include, then opens the form: Bug or Feedback, a description, what the reviewers will receive, and the consent line.
- **Under each answer:** <i>Report this answer</i>, which starts the same form with that turn already selected.
- **After sending:** a confirmation, with a link to the tracker issue when a delivery opened one.
- **In the console:** the Reports page lists every report, next to the ratings from [feedback](ext-feedback.html).

## Options {#options}

<div class="table"><table>
<thead><tr><th>Option</th><th>Default</th><th>What it does</th></tr></thead>
<tbody>
<tr><td><code>deliveries</code></td><td><code>()</code></td><td>Where a stored report goes next, in this order. With none, the report is only stored.</td></tr>
<tr><td><code>consent_label</code></td><td><code>None</code></td><td>The sentence next to the consent checkbox. With <code>None</code> the chat uses its own: "I agree to share these messages with the people who review reports."</td></tr>
<tr><td><code>message_action</code></td><td><code>True</code></td><td><code>False</code> drops <i>Report this answer</i> under each answer. The header button stays.</td></tr>
<tr><td><code>max_transcript_turns</code></td><td><code>10</code></td><td>How many of the last turns a delivery sees when the filer shared the whole conversation.</td></tr>
<tr><td><code>max_transcript_chars</code></td><td><code>50_000</code></td><td>The most text a selection of turns may hold. A larger one is refused with a 422, never cut.</td></tr>
<tr><td><code>default_include_conversation</code></td><td><code>True</code></td><td>Announced to clients as the starting state of an "include this conversation" checkbox. The chat that ships does not use it: there the filer selects turns instead.</td></tr>
<tr><td><code>policy</code></td><td><code>None</code></td><td class="wrap-code">Your own admission rule: an object with <code>async validate(db, principal, report)</code>, run before anything is stored. It may expose <code>max_description_chars</code> so the form shows a limit lower than 10,000; enforcing it is the policy's job.</td></tr>
<tr><td><code>reports_searchable</code></td><td><code>False</code></td><td>Lets conversation search reach the excerpts in the filer's <i>Reports by you</i> section.</td></tr>
<tr><td><code>excerpt_delete_hint</code></td><td>a default sentence</td><td>The confirmation shown when the filer deletes an excerpt from that section.</td></tr>
</tbody></table></div>

The deliveries that ship, all imported from `rb2.bugreports`:

<div class="table"><table>
<thead><tr><th>Delivery</th><th>What it does</th></tr></thead>
<tbody>
<tr><td class="wrap-code"><code>GitHubIssue(repository, token)</code></td><td class="wrap-code">Opens an issue in <code>owner/repo</code> with the description, the filer and the diagnostics. <code>labels=</code> maps the report kind to a label (by default <code>bug</code> and <code>enhancement</code>), and <code>draft=</code> takes a function of yours that writes the title and body. The issue's address is saved on the report.</td></tr>
<tr><td class="wrap-code"><code>SlackMessage(channel, token)</code></td><td>Posts a summary to the channel, mentions the filer when their email matches a workspace member, and links the issue a delivery before it opened.</td></tr>
<tr><td class="wrap-code"><code>ReviewerShare(emails)</code></td><td>Invites the reviewers, read-only, to what the filer shared. It needs <a href="ext-shares.html">shares</a> installed, and an app configures at most one.</td></tr>
</tbody></table></div>

A delivery of your own is an async callable `(report, transcript, *, prior)`. One environment variable: `RAGBITS_BUG_REPORTS_PER_HOUR` (default 20) caps how many reports one person may file in an hour. Over it, the route answers 429; `0` removes the cap.

## How it works {#how-it-works}

- **Storage.** One row per report, per tenant, in the app's own database: the kind, the description, the conversation and the selected message ids, the consent, and a few diagnostics from the browser (the run id, the page address without its query string, the user agent, the viewport size). There is no screenshot.
- **Filing.** `POST /api/bug-reports` stores the row. The conversation is optional, because the app itself may be what is broken. When one is named it must be the caller's own, or the route answers 404.
- **Consent.** Without consent, no conversation text is read at all. With it and a selection, a delivery receives exactly the selected turns (each a message and its answer) as plain text: no tool calls, no artifacts. A report may select up to 100 messages.
- **Deliveries.** They run in order after the row is committed. Each is best-effort and none is retried: one that fails is logged, the next still runs, and the report stays filed. A later delivery sees the results of the earlier ones, which is how the Slack message names the issue.
- **Excerpts.** With `ReviewerShare`, a selection is copied into a new read-only conversation, called an excerpt, that the filer owns and the reviewers are invited to. The source conversation is never shared in its place. The form previews the excerpt before sending (`POST /api/bug-reports/excerpt-preview`). Afterwards the filer finds it under <i>Reports by you</i> in the sidebar, and deleting it takes the share back.
- **Erasure.** Deleting a conversation keeps the reports filed about it, with the description, but clears the link to the conversation, the selection, the consent and the filer. Erasing a tenant deletes every report.
- **The hourly cap.** It is counted from the stored rows, in the same transaction as the insert, so it survives a restart and holds under a burst.
- **When it is off.** `RAGBITS_DISABLE_EXTENSIONS=bugreports`, or `disabled("bugreports")` in the list, removes the route and the button. Wrap the entry in `behind_feature_flag(...)` to let an operator switch it at runtime from the console's Plugins page.

## Related {#related}

- [feedback](ext-feedback.html): a thumb and a reason on one reply, rather than a written report.
- [shares](ext-shares.html): what `ReviewerShare` uses to invite the reviewers.
- [search](ext-search.html): reaches excerpts when `reports_searchable` is on.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-bugreports`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-bugreports), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
