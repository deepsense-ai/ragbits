# rb2-feedback

Message ratings for the ragbits serving layer: thumbs up/down on one assistant message, with an
optional reason and note. Installing this distribution is what turns the feature on — it declares a
`rb2.extensions` entry point, so the server discovers it, applies its `message_feedback` table,
mounts `POST/DELETE /api/feedback`, announces itself under `/api/config`'s `features.feedback`, and
merges stored ratings into the owner's conversation replay.

## Conversation rating (opt-in)

`feedback(conversation_rating=True)` also offers a conversation's owner one current **conversation
rating** — an integer 0–5, where 0 is a rating and no row is *unrated*
([`contract/insights/v1.md`](https://github.com/deepsense-ai/ragbits/blob/main/contract/insights/v1.md) §3). It is off by default and is the application's choice, never a console
setting:

- `/api/config` announces it at `features.feedback.conversation_rating`
  (`{"enabled": true, "min": 0, "max": 5}` or `{"enabled": false}`);
- `PUT /api/feedback/conversations/{conversation_id}/rating` with `{"rating": 0..5}` sets it and
  `DELETE` on the same path clears it (idempotent). Only the owner may: a share recipient, another
  user or another tenant gets the missing-conversation 404. While the application has not opted in
  every call is `404 Conversation ratings are not enabled`;
- the owner's replay carries `conversation_rating: {"rating", "rated_at"} | null`;
- it lives in its own `feedback/conversation_ratings` table, apart from the message thumbs, and is
  never sent to a `FeedbackSink`. A conversation erase keeps it with the owner removed; a tenant erase
  deletes it.

The widget offers it above the composer once an assistant has answered: an explicit 0, five stars
and a separate "Clear rating", with a status line and a "Not now" that puts it aside.

With the `analytics` extra (`rb2-feedback[analytics]`) the `rb2.analytics.datasets` entry point
contributes `feedback.conversation_ratings` — one row per rated conversation, so counts and means
exclude the unrated, whose number is the `unrated` metric. A rating kept after its conversation was
erased is `retained` and names no tenant, conversation or agent.
