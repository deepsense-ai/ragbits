# Message feedback

A thumbs up or down on one assistant message, with an optional category and free-text note.
Feedback is deliberately a REST sibling of the `/agui` stream, not an AG-UI event: a rating
happens after a run has already finished, sometimes long after, so it has no natural place on a
stream that's already closed.

## Where it lives

`POST /api/feedback` and `DELETE /api/feedback` write to `message_feedback`, one row per
`(tenant_id, conversation_id, message_id)`:

| Column | Meaning |
| --- | --- |
| `rating` | `up` or `down` |
| `category` | Optional, e.g. `incorrect`, `incomplete`, `unsafe`, `unhelpful`, `slow`, `other` — an open set validated at the API boundary, not a DB `CHECK` |
| `comment` | Optional free text, up to 4000 characters |
| `user_id` | Attribution only — not part of the primary key; ownership is enforced by a `WHERE EXISTS` against the owning conversation, not by this column |

Re-rating the same message upserts in place — one row, not a history of votes. Un-rating deletes
it. `DELETE /api/feedback` is idempotent by design: clearing a rating that doesn't exist, or
isn't yours, still returns `204`, never `404`/`403` — otherwise the response code itself would
tell a non-owner whether a rating exists.

## A bare click never erases a note

Whether `category`/`comment` were present in the request body at all — not merely non-empty —
decides what a write does:

- **Absent** from the body → set the rating, leave any existing note untouched.
- **Present**, even as `null` → overwrite or clear the note.

This is what makes two racing writes commute correctly: a user presses 👎, then immediately types
and sends a note. Nothing serializes the two requests, so without this distinction the first
request (rating only) could land *after* the second (rating + note) and silently wipe the note
the user just wrote — a real bug caught before shipping.

## The message-id race, and why it's tolerated

A turn's events are only persisted once the stream finishes — see
[Persist and resume conversations](../conversation-history/persist-and-resume.md). A user can
click 👍 on the final message the instant it renders, which can beat the server's own write of
that message to the database. `POST /api/feedback` deliberately does not validate `message_id`
against stored events for this reason; the frontend's history client retries once, 700ms later,
on a `404`. This is a known, tracked rough edge — closing it properly means persisting the
conversation row at turn start rather than turn end, which is a separate, larger change.

## Rendering

Thumbs render on every finished assistant text message — never on a message still streaming, and
never on an error row (a crash is reported through [bug reports](bug-reports.md) instead, from
the widget header, not inline). They sit at low opacity by default and go full-opacity on
hover or focus — not hover-only, since touch devices have no hover state. The lit thumb reflects
what the server holds, not the click itself: a write that fails reverts the optimistic UI back to
the previous state.

A server that doesn't enable rating at all (`/api/config`'s `feedback.like`/`dislike` both
disabled) renders no thumbs UI whatsoever — the widget never invents an affordance the server
hasn't advertised.

## Retention and erasure

Covered in full in
[Retention and erasure](../conversation-history/retention-and-erasure.md#a-note-on-annotations):
a retention purge clears only the `comment` text, keeping `rating`/`category` so thumbs-down
rates stay measurable over content that has aged out. Erasure deletes the row outright, same as
any other conversation content.

## Decisions behind this

- **ADR 0016 — Feedback and bug reports are REST siblings of the AG-UI stream.** The full design
  record: why REST and not events, why two tables instead of one, the note-preservation rule, and
  why `user_id` is attribution rather than identity.
- **Task 0035 — owner-scope feedback and bug-report reads.** A conversation's owner check applies
  to every feedback write; see
  [Tenant and owner isolation](../authentication-and-isolation/tenant-and-owner-isolation.md).
- **Task 0020 — persist the conversation row at turn start.** Filed to close the message-id race
  at its root instead of retrying around it.
