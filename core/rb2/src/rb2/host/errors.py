"""Every refusal the conversation-session surface issues, and the wire code that carries it.

A runtime is a *semi-trusted* client: it runs the project's own agent, so a legitimate one
deserves an answer precise enough to act on — retry, re-register, or exit because it has been
fenced. A forged one deserves nothing. Both are served by the same rule: the **code** is precise,
the **message** is a constant. No refusal ever echoes an identifier the caller sent, and no
refusal distinguishes "that conversation is not yours" from "that conversation does not exist" —
the pair of them would be an enumeration oracle over exactly the thing this boundary exists to
protect (ADR 0127 §3).

Codes travel as ``{"error": {"code", "message"}}`` and are mapped back to these classes by
:mod:`rb2.host.session_client`, so a runtime catches a type rather than matching a string.
"""

from __future__ import annotations


class SessionError(Exception):
    """Base of every conversation-session refusal.

    ``code`` is the wire vocabulary and ``status`` the HTTP status the transport answers with.
    ``message`` is fixed per class: a caller learns *which check* failed, never *what the host
    knows*.
    """

    code = "session_error"
    status = 400
    message = "The conversation capability could not serve this request"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.message)

    def as_wire(self) -> dict:
        return {"error": {"code": self.code, "message": str(self)}}


# --- the capability itself --------------------------------------------------------------------


class CapabilityInvalid(SessionError):
    """The token is absent, malformed, signed by another key, or names a run the host never
    admitted. One class for all four on purpose: they are indistinguishable to a forger, and
    telling them apart would say whether a guessed run id exists."""

    code = "capability_invalid"
    status = 401
    message = "A valid conversation capability is required"


class CapabilityExpired(SessionError):
    """The capability's ``expires_at`` has passed. Renewal is host-initiated (ADR 0127 §3): a
    runtime that sees this waits for the host to hand it a new one on the dispatch channel, and
    never asks for one."""

    code = "capability_expired"
    status = 401
    message = "The conversation capability has expired"


class CapabilityRevoked(SessionError):
    """The run was released, erased, fenced or revoked by an operator. Terminal for this run —
    a retry with the same capability can only be refused again."""

    code = "capability_revoked"
    status = 403
    message = "The conversation capability has been revoked"


class StaleGeneration(SessionError):
    """The capability names an older generation of its runtime's scope: this process has been
    replaced. A runtime receiving this **must** stop executing and exit (agent-image v2)."""

    code = "stale_generation"
    status = 409
    message = "The runtime generation has been replaced"


class ScopeViolation(SessionError):
    """The request named a project, tenant, principal, conversation, table or namespace other
    than the one the capability is bound to. A capability is never widened by anything the caller
    sends — the identifier is refused, not intersected."""

    code = "scope_violation"
    status = 403
    message = "The request is outside the capability's scope"


class NotPermitted(SessionError):
    """The capability verifies and its run is live, but the principal's permission on the
    conversation no longer covers this operation. Revalidated on every access, so a share
    withdrawn mid-turn stops the next read."""

    code = "not_permitted"
    status = 403
    message = "The principal is not permitted to perform this operation"


class ConversationErased(SessionError):
    """The conversation was erased while this run held its capability. Refusing here is what
    stops a late write from resurrecting deleted data (ADR 0127 §3)."""

    code = "conversation_erased"
    status = 410
    message = "The conversation no longer exists"


# --- the request ------------------------------------------------------------------------------


class NotFound(SessionError):
    """The named thing — a file ref, a commit id — is not reachable from this conversation.
    Deliberately the same answer for "does not exist" and "exists elsewhere"."""

    code = "not_found"
    status = 404
    message = "No such object in this conversation"


class PayloadTooLarge(SessionError):
    """A bound this surface declares was exceeded — an upload over the file cap, a request body
    over the transport cap. Pages clamp rather than refuse; bytes refuse."""

    code = "payload_too_large"
    status = 413
    message = "The payload exceeds the limit this capability allows"


class BadRequest(SessionError):
    """The operation exists but its arguments do not parse. Carries no caller input back."""

    code = "bad_request"
    status = 400
    message = "The request could not be understood"


class UnsupportedOperation(SessionError):
    """A declared operation this host has no handler installed for. The commit pipeline (T09),
    checkpoints (T10) and the event channel (T14) are installed by the host that owns them; a
    host without them refuses the operation rather than improvising one."""

    code = "unsupported_operation"
    status = 501
    message = "This host does not serve that operation"


class CommitConflict(SessionError):
    """A commit id was reused for a different payload — :class:`rb2.history.host_schema.
    CommitMismatch` on the wire. Never retried: the runtime prepared two different records under
    one id, which is a bug in the runtime, not a transient failure."""

    code = "commit_conflict"
    status = 409
    message = "The commit id is bound to a different payload"


class InsecureTransport(SessionError):
    """A network-transport request arrived without TLS. A configuration refusal, answered to the
    caller so a misconfigured runtime fails loudly instead of sending a capability in clear."""

    code = "insecure_transport"
    status = 403
    message = "This surface requires an authenticated encrypted transport"


#: Wire code → class, for the client's inverse mapping. Built from the classes so a new refusal
#: cannot be added without becoming decodable.
BY_CODE: dict[str, type[SessionError]] = {
    cls.code: cls
    for cls in (
        CapabilityInvalid,
        CapabilityExpired,
        CapabilityRevoked,
        StaleGeneration,
        ScopeViolation,
        NotPermitted,
        ConversationErased,
        NotFound,
        PayloadTooLarge,
        BadRequest,
        UnsupportedOperation,
        CommitConflict,
        InsecureTransport,
    )
}
