# Rename and delete conversations

Both operations are owner-scoped HTTP endpoints on the conversation registry. Only the conversation's owner can perform them — a recipient of a shared conversation has read access only.

## Rename

`PATCH /api/conversations/{conversation_id}` with the new title. The shape is validated first (cheap, no database round-trip), then the update — taken under the conversation's row lock, so it never interleaves with a turn being written — is scoped by the caller's tenant **and ownership**: a rename that touches zero rows is a 404, whether the conversation doesn't exist or simply isn't the caller's. A conversation also receives a derived title automatically from its first user message; rename overrides it.

## Delete

`DELETE /api/conversations/{conversation_id}` (returns 204). Delete is not a soft hide — it is **erasure**: both histories (the event log the user saw and the agent memory), annotations, referenced attachment blobs, and every identifying field of the registry row are removed immediately, and any shares of the conversation are revoked with it.

What remains is a **gravestone** — the registry row with `status='deleted'` and all identifying columns nulled. It exists so a run that was already streaming when the delete landed cannot resurrect the conversation by persisting late: the write path raises on a gravestone, and the erased id stays permanently dead.

The full semantics — what exactly goes, what survives and why, and how erasure differs from time-based retention — are on [Retention and erasure](retention-and-erasure.md).
