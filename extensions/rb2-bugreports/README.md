# rb2-bugreports

User-filed bug reports and feature ideas for the ragbits serving layer. Installing this distribution
turns the feature on — it declares a `rb2.extensions` entry point, so the server discovers it,
applies its `bug_reports` table, mounts `POST /api/bug-reports` (with the per-user hourly flood
guard), and announces itself under `/api/config`'s `features.bugreports`.

## Deliveries

```python
from rb2.bugreports import GitHubIssue, ReviewerShare, SlackMessage, bugreports

app.use(
    bugreports(
        deliveries=[
            ReviewerShare(["qa@acme.com"]),
            GitHubIssue("acme/app", token=github_token, conversation_url=url_of),
            SlackMessage("#feedback", token=slack_token, conversation_url=url_of),
        ],
        consent_label="I confirm this conversation contains no confidential information.",
    )
)
```

The row is the record; deliveries are outlets it is handed to afterwards, in order, each
best-effort and none retried. A delivery sees the conversation's transcript only with the filer's
consent, and only the turns the filer selected when the report names `message_ids`
([ADR 0180](../../docs.old/adr/0180-a-report-may-select-the-turns-it-shares-and-no-delivery-widens-that-consent.md)).
For such a selection `GitHubIssue` and `SlackMessage` never link the source conversation: their
`conversation_url` links only the excerpt a `ReviewerShare` made of it
([ADR 0185](../../docs.old/adr/0185-a-selected-report-is-shared-as-an-allowlisted-excerpt-conversation.md)),
so without a `ReviewerShare` they link nothing. The entry point configures none. See
[ADR 0115](../../docs.old/adr/0115-a-filed-report-is-handed-to-configured-deliveries-after-the-row.md)
and [Bug reports](../../docs.old/how-to/extensions/accept_bug_reports.md).
