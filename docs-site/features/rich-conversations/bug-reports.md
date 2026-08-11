# Bug reports

A "report" button in the widget header — the only entry point — opens a modal where a user
describes a problem and, if a conversation is open, opts in to letting the team read it. It is
intentionally small: no dedup, no routing, no triage UI, no file attachments in this shipped
slice, and no screenshot capture.

## Filing a report

The modal (`BugReportModal`) collects:

- A **Bug** / **Feedback** toggle (`kind`), defaulting to `bug`.
- A required free-text `description`, up to 10,000 characters.
- A **"Let the team read this conversation"** checkbox, shown only when a conversation is open,
  and checked by default.

`POST /api/bug-reports` writes an append-only row to `bug_reports`:

| Column | Meaning |
| --- | --- |
| `kind` | `bug` or `feedback` |
| `conversation_id`, `message_id` | Set only when the report was filed with a conversation open; `NULL` for an app-level report |
| `include_conversation` | The consent checkbox's value |
| `diagnostics` | See below |
| `status` | `new` today — no triage lifecycle ships with this slice, just the column reserved for one |
| `external_ref` | Reserved for a future issue-tracker id; nothing writes it yet |

Filing a report against a conversation you don't own 404s regardless of the consent checkbox —
`include_conversation` is a grant for a human reviewer to read the conversation, so it can never
be looser than "the filer actually owned it." See
[Tenant and owner isolation](../authentication-and-isolation/tenant-and-owner-isolation.md).

## What "diagnostics" actually is

The client sends the run in flight when the modal opened, the current URL, the browser's user
agent string, and the viewport size. The server keeps only that allowlisted shape and silently
drops anything else the client includes — the URL itself is stripped to scheme, host, and path,
because a query string routinely carries session tokens. There is no screenshot and no DOM
capture; diagnostics are text-only, by design, so nothing sensitive can ride along in a field
nobody thought to scrub.

## Rate limiting

Filing is capped per (tenant, user) per rolling hour — `RAGBITS_BUG_REPORTS_PER_HOUR`, default
20, `0` disables the cap. The count-and-insert happens under one advisory lock held to commit, not
a separate check followed by an insert, so a burst of concurrent requests can't all slip through
the same momentarily-stale count. A request over the cap gets `429` with `Retry-After: 3600`.

## Retention and erasure

A bug report is the one deliberate exception to conversation erasure: it survives, because it's
an operational record with its own triage lifecycle — a team may be mid-triage on it when the
conversation it references gets deleted. What erasure actually does is scrub it of everything
that links back to the conversation or its filer: `conversation_id`, `message_id`, and `user_id`
are nulled, and `include_conversation` is forced to `false`. `description`, `diagnostics`,
`status`, and `kind` are left exactly as filed. A retention TTL purge, by contrast, never touches
`bug_reports` at all — only erasure scrubs it. Full detail in
[Retention and erasure](../conversation-history/retention-and-erasure.md).

## Decisions behind this

- **ADR 0016 — Feedback and bug reports are REST siblings of the AG-UI stream.** Also covers why
  a bug report can exist with no conversation and no run at all.
- **Task 0016 — feedback and bug report capture.** The originating task; its "kept deliberately
  small" note is why triage, dedup, and attachments are explicitly out of scope here.
- **Task 0035 — owner-scope feedback and bug-report reads.** The conversation-ownership check on
  `include_conversation`.
