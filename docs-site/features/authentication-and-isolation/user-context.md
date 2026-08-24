# User context

Agent code — a registered function, a Pydantic AI agent, anything the framework runs a turn
through — sometimes needs to know *who* it's talking to: to personalize a response, to scope a
tool call to the caller's own data, to decide what a confirmation is even asking permission for.
`UserContext` is the one place that identity is exposed, and it is sourced exclusively from
server-verified auth state.

## From `Principal` to `UserContext`

The HTTP layer resolves a [`Principal`](browser-authentication.md#identity-principal) once per
request and threads it through a `TurnContext`. `user_context_from(ctx)` then builds the object
agent code actually sees:

```python
@dataclass
class UserContext:
    tenant_id: str
    conversation_id: str
    run_id: str | None = None
    user_id: str | None = None
    email: str | None = None
    groups: list[str] = field(default_factory=list)
    forwarded_props: dict[str, Any] = field(default_factory=dict)
```

```python
return UserContext(
    tenant_id=ctx.tenant_id,
    conversation_id=ctx.conversation_id,
    run_id=run_input.run_id,
    user_id=principal.user_id if principal else None,
    email=principal.email if principal else None,
    groups=list(principal.groups) if principal else [],
    forwarded_props=forwarded,
)
```

`user_id`, `email`, and `groups` always come from the authenticated `Principal` — never from
`forwarded_props`, which carries whatever the client sent as app-level settings on the request.
Client-supplied data and server-verified identity are kept in visibly separate fields precisely
so agent code can't be tricked into treating a spoofable client field as who the caller is.

## Where the identity ends up in storage

`_persist_turn` derives `user_id = ctx.principal.user_id if ctx.principal else None` and passes
it to `store.turn(tenant_id, conversation_id, user_id=user_id)`. This is the only place
`conversations.user_id` — the column [owner isolation](tenant-and-owner-isolation.md) is built
on — gets set, and it is only ever set on a conversation's first turn.

## The dev escape hatch

Running without Google OAuth2 configured (local development, CI) doesn't mean running without
identity. `RAGBITS_AUTH_DISABLED=1` installs `NoAuthProvider` at the end of the identity chain, which
answers every request with a dev `Principal` built from `RAGBITS_USER_ID` / `RAGBITS_TENANT_ID`
(defaulting to `dev` / `demo-tenant`) instead of rejecting it. That principal carries
`anonymous=True`, which is what sharing and connections refuse — and what relaxes the ownership
checks on conversations written before anyone signed in.

Being a provider rather than a branch matters twice over. With the flag unset the object is
simply not in the chain, so there is no bypass path in the code at all. And it **refuses to
construct on a non-localhost `http://` origin** — a deployment a browser can reach, answering
every request as a synthetic administrator, now fails the boot instead of logging a warning and
carrying on. Because those env vars are read per request, tests and local scripts can
simulate two distinct users sharing a tenant just by changing `RAGBITS_USER_ID` between calls —
this is exactly how the per-user isolation test suite exercises "alice" and "bob" without running
real OAuth2.

The escape hatch only fires when *no* credential was presented at all. A bearer token or cookie
that fails verification still 401s — the dev path is a fallback for absence, not a bypass for
invalid credentials.

## Decisions behind this

- **PR #18 (`feat/auth-user-context`)** introduced `Principal`, `UserContext`, and the
  `TurnContext.principal` field this all flows through.
- **Devlog 0013 — per-user isolation baseline** is what turns `conversations.user_id` from a
  recorded fact into an enforced boundary — see
  [Tenant and owner isolation](tenant-and-owner-isolation.md).
