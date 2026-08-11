# Tenant and owner isolation

Two nested boundaries decide who can see a conversation. **Tenant** is the outer one — an
organization or a host app's whole user base, derived once at sign-in (see
[Browser authentication](browser-authentication.md#tenant-derivation)). **Owner** is the inner
one — the single user within that tenant a conversation actually belongs to. Before this
boundary existed, every user sharing a `tenant_key` — every colleague on the same Google
Workspace domain — could list, open, rename, and permanently delete every other user's
conversations. That was not a hypothetical: it was what the code did.

## The owner predicate

Ownership is one small, reused function:

```python
def owned_by(row_user_id: str | None, caller_user_id: str, *, allow_null_owner: bool) -> bool:
    if row_user_id is None:
        return allow_null_owner
    return row_user_id == caller_user_id
```

`allow_null_owner` is always passed as whether auth is currently disabled. A `NULL`-owner
conversation (one created while `RAGBITS_AUTH_DISABLED` was set — see
[User context](user-context.md#the-dev-escape-hatch)) stays visible only while auth is *still*
disabled; the moment real authentication is turned on, those rows become invisible and
API-undeletable — only operator-level retention or erasure can touch them. Note what
`allow_null_owner` does *not* do: a row with a real owner is never visible to anyone else, dev
mode or not. The escape hatch only widens access to ownerless rows.

## Enforcement, route by route

| Route | Enforcement |
| --- | --- |
| `GET /api/conversations` | Filtered in SQL: `WHERE ... AND (user_id = %s OR user_id IS NULL)` |
| `GET /api/conversations/{id}` | Tenant-scoped fetch, then `owned_by(...)` in Python — `404` if false |
| `PATCH /api/conversations/{id}` (rename) | Owner predicate baked into the locked `UPDATE`'s `WHERE`; zero rows updated → `404` |
| `DELETE /api/conversations/{id}` | `owned_by(...)` pre-check before erasure runs — `404` if false |
| `POST /agui` (continuing an existing thread) | Not-owned → the run is refused with a `RunErrorEvent(message="conversation not found", code="not_found")`, not silently appended to |
| `GET /blobs/{id}` | `owns_blob(...)` — see below |

Not-found and not-yours read identically as `404`, never `403` — the same convention the store
already used for a conversation in the wrong tenant. A `404` leaks nothing about whether the
conversation exists at all.

One deliberate asymmetry: the fetch behind `GET /api/conversations/{id}` is tenant-scoped only,
*not* owner-scoped, at the storage layer — the owner check is applied by the caller afterward.
`/agui`'s continuation path needs to tell "doesn't exist" (start a fresh conversation) apart from
"exists, but isn't mine" (refuse the run) — an owner-filtered fetch would collapse both into
"not found" and let the insert-on-conflict path silently append a turn to someone else's
conversation under the wrong assumed SDK.

## Blob ownership

A blob is content-addressed and deduplicated within a tenant — identical bytes uploaded by two
different users become one row. That makes a single "owner" column on the blob itself the wrong
shape: it would either grant the second uploader nothing, or silently revoke the first uploader's
access when a second one arrives. Instead, ownership is a link table:

```sql
CREATE TABLE IF NOT EXISTS conversation_blobs (
    tenant_id       TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    blob_ref        TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, conversation_id, blob_ref)
);
```

`owns_blob(tenant_id, ref, user_id, allow_null_owner)` is true if the caller owns a live
conversation whose memory-blob pointer equals the ref, or owns a live conversation with a link to
it. Every uploader who was ever legitimately served a piece of content gets a link, so dedup never
grants-then-revokes access to a later legitimate uploader — and never grants access to someone
who merely learned the content's hash.

**Rows are written only at the server's own blob-materialization points** — upload dehydration
and stored agent artifacts — never derived from transcript text. The turn's stored refs travel on
`TurnContext.blob_refs` and are linked inside the same `store.turn(...)` call that persists the
turn's events, so the links commit atomically with everything else.

The earlier design this replaced derived blob ownership by scanning the caller's own transcripts
for a matching `blob://<sha>` substring. Any tenant member who typed, or was merely told, a
blob's hash could self-grant access by mentioning it in a message. Two guards close that off
completely:

- `dehydrate_attachments` rejects any `url`-source attachment shaped like `/blobs/...` or
  `blob://...` — a legitimate client only ever uploads via a `data` source, so a `url` source in
  that shape is a smuggling attempt.
- `GET /blobs/{id}` validates the id is a bare 64-character hex sha256 before running any query —
  rejecting `%25`, mixed case, or malformed ids at the door rather than letting them reach a
  `LIKE`-style comparison.

## The race the pre-check alone can't close

`/agui`'s ownership pre-check runs at stream *start*; persistence happens at stream *end*. A
thread id that didn't exist yet at pre-check time can be created by someone else in between.
`HistoryStore.turn()` closes that window itself: it selects the conversation row
`FOR UPDATE` and raises `ConversationOwnershipError` if the row already has a different owner.
The turn's body — and any side effects it would have had — never runs. This is a backstop, not
the primary defense; the route-level checks above are what a normal request actually hits.

## What still relies on the conversation boundary alone

`agui_events`, `turns`, `llm_calls`, and `claude_sessions` have no owner column and no route that
reads them directly — they're protected only by being reachable exclusively through their owning
`conversations` row. Any future endpoint that reads one of these tables directly must re-derive
the owner check itself; nothing else guards them.

## Decisions behind this

- **Devlog 0013 — per-user isolation baseline** (task 0034) is the design record for this
  boundary: the rejected transcript-scan design, the `conversation_blobs` link table, and the
  `NULL`-owner rule.
- **A follow-up task (0035)** notes that message feedback and bug reports were *not* scoped by
  this change — `POST /api/feedback` was still a log-only stub on this branch, so there was
  nothing yet to scope. See the feedback and bug reports docs for what that feature scopes on its
  own.
- **ADR 0017 — conversation sharing is a read grant layered over owner isolation** builds directly
  on this: a share grant widens read access without touching who the owner is. The isolation
  work's blob-ownership lesson — never derive access from transcript text — is the explicit frame
  that ADR reasons under.
