"""The two seams an application fills in around sharing: who can be named, and who is told.

Sharing itself — the grant, the pending invite, the org link — is the extension's and needs no
help. Two things around it are the application's business, because they reach outside the
server:

* **A user suggester** answers "who could I mean" while the owner types into the share dialog —
  the address book, an HR directory, the identity provider's search. The identity seam's
  :class:`~rb2.core.identity.UserDirectory` resolves an *exact* address and names known ids; it
  deliberately does not search, and this seam is where a search comes from.
* **A share notifier** is told after a grant lands or an invite is parked — a chat message, an
  email, an audit line. It is an outlet, never the store: the grant exists before the notifier
  hears of it, and a notifier that raises is logged and never fails the owner's request. That is
  the same rule ``rb2-feedback`` states for its sinks, for the same reason — the user's action
  was recorded, and failing their request afterwards would be a lie.

Both are handed over inside the extension object (ADR 0098)::

    from rb2.shares import shares
    app.use(shares(suggest_users=my_directory.search, notify=my_slack.share_dm))
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from rb2.ext import Principal

logger = logging.getLogger("serve")

__all__ = [
    "ShareEvent",
    "ShareNotifier",
    "SharesState",
    "SuggestedUser",
    "UserSuggester",
    "notify_share",
    "suggest_users",
]


@dataclass(frozen=True)
class SuggestedUser:
    """One row a suggester answers with: enough to show and to invite. ``email`` is what the
    invite route takes, so it is the one required field; ``user_id`` and ``name`` decorate."""

    email: str
    name: str | None = None
    user_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {"email": self.email, "name": self.name, "user_id": self.user_id}


class UserSuggester(Protocol):
    """Answers a partial name or address with people the caller may invite.

    Called with the *caller's* principal so an implementation can scope the search — to the
    caller's tenant, to what they are allowed to see — and with the query as typed (already
    stripped; may be empty, which an implementation may answer with a short default list or
    nothing). ``limit`` is the most the route will forward; returning more is harmless.
    """

    async def __call__(self, principal: Principal, query: str, *, limit: int) -> list[SuggestedUser]: ...


#: Whether the recipient was granted outright or the invite was parked for their first sign-in.
ShareStatus = Literal["granted", "pending"]


@dataclass(frozen=True)
class ShareEvent:
    """What a notifier is told: one conversation reached one more person.

    ``recipient_user_id`` is set for a granted share and ``None`` for a pending one; ``recipient_email``
    is always set — it is what the owner typed and what a notifier outside this server can reach the
    person by. ``owner_*`` name the sharer from their principal. ``conversation_title`` is the row's
    title at share time, or ``None`` before the first turn named it. ``note`` is what the owner wrote
    to go with the share, or ``None``: raw text (up to 500 characters, newlines included), so a
    notifier escapes it for wherever it posts it, as it would any user input.
    """

    tenant_id: str
    conversation_id: str
    conversation_title: str | None
    owner_user_id: str
    owner_email: str | None
    owner_name: str | None
    recipient_email: str
    recipient_user_id: str | None
    permission: str
    status: ShareStatus
    note: str | None = None


class ShareNotifier(Protocol):
    """Told after a share is recorded. Best-effort, off the request path, never the store."""

    async def __call__(self, event: ShareEvent) -> None: ...


async def suggest_users(suggester: UserSuggester | None, principal: Principal, query: str, *, limit: int) -> list[dict]:
    """Run the suggester and shape its answer for the wire — an empty list when none is configured
    or when it raises: a broken address book must not break the share dialog, only its
    autocomplete."""
    if suggester is None:
        return []
    try:
        found = await suggester(principal, query, limit=limit)
    except Exception:
        logger.exception("user suggester %r failed for query %r", suggester, query)
        return []
    return [user.to_payload() for user in list(found)[:limit]]


#: Fallback strong references for an app built outside the serve lifespan (nothing to hand them to).
_orphan_tasks: set[asyncio.Task] = set()


async def _run_notifier(notifier: ShareNotifier, event: ShareEvent) -> None:
    try:
        await notifier(event)
    except Exception:
        logger.exception(
            "share notifier %r failed (conversation=%s, recipient=%s)",
            notifier,
            event.conversation_id,
            event.recipient_email,
        )


@dataclass(frozen=True)
class SharesState:
    """The extension's state (ADR 0256): what its lifespan yields — the server's tracked background
    tasks, which a notification runs on."""

    background_tasks: set[asyncio.Task] | None = None


def notify_share(tracked: set[asyncio.Task] | None, notifier: ShareNotifier | None, event: ShareEvent) -> None:
    """Tell the notifier, off the request path.

    The grant is already stored by the time this runs, so the owner never waits on a chat API. The
    task is tracked on ``tracked`` — the server's background tasks, from :class:`SharesState` — so
    shutdown gives it a bounded grace and it cannot be garbage-collected mid-flight — the idiom
    ``rb2-feedback`` and the annotations extension share. ``None`` (no serve lifespan) holds it
    on a module-level fallback.
    """
    if notifier is None:
        return
    if tracked is None:
        tracked = _orphan_tasks
    task = asyncio.create_task(_run_notifier(notifier, event))
    tracked.add(task)
    task.add_done_callback(tracked.discard)
