# rb2-feedback

Message ratings for the ragbits serving layer: thumbs up/down on one assistant message, with an
optional reason and note. Installing this distribution is what turns the feature on — it declares a
`rb2.extensions` entry point, so the server discovers it, applies its `message_feedback` table,
mounts `POST/DELETE /api/feedback`, announces itself under `/api/config`'s `features.feedback`, and
merges stored ratings into the owner's conversation replay.
