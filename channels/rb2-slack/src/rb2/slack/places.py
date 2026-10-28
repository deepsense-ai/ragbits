"""Shared places: a Slack channel or group DM that executes as its own account (ADR 0197).

Where a message is decides whose turn it is. A **1:1 DM** is one person: the Slack user is resolved
through their account link, and the turn runs as them — their connections, their memory, their roles
(ADR 0186). Anywhere else is a **place**: more than one person reads the thread, so nobody's own
resources may be reached from it. A place is admitted only when an administrator enabled it
(``admin.py``), which provisioned an account for it through the identity seam — no address, no
sign-in, roles and grants of its own, in the one tenant the workspace is bound to
(``SlackSettings.tenant``). Its turns run as that account, and the person who wrote the message rides
beside it as the turn's :class:`~rb2.core.principal.Speaker`, recorded and never consulted for
access. People in an enabled place need no account link: they are speakers, not principals.

A group DM is a place too, and admitted the same way. Treating it as a person's would hand the first
speaker's credentials and memory to everyone else in it; treating it as unaddressable would make a
private room the one place the bot cannot be asked. An administrator enables one like a channel, from
the console's list of places where someone asked.

The place's identity is ``slack-place`` / ``<team>:<channel>`` — workspace-qualified, because a
channel id is unique only within its workspace, and named under a provider no person's link can use.
The channel vouches for nothing here either: it presents the identity, the seam answers the
principal, and the place row this channel wrote when it was enabled must name the same account in the
same tenant, or nobody is admitted.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from rb2.core.identity import Absent, Rejected, Resolved
from rb2.core.adapter import AppCut, MemoryStamp

from .account_link import PROVIDER, slack_subject
from .events import InboundMessage
from .store import EXTENSION_ID, ThreadStore

logger = logging.getLogger("serve")

#: The identity provider a place's account is resolved under — never one a person links through.
PLACE_PROVIDER = f"{EXTENSION_ID}-place"

#: Slack's channel types. ``im`` is the one personal place; the rest are shared.
PERSONAL_CHANNEL_TYPES = frozenset({"im"})
SHARED_CHANNEL_TYPES = frozenset({"channel", "group", "mpim"})


def place_subject(team_id: str, channel_id: str) -> str:
    """A place's identity subject — the workspace and the channel, as a person's is workspace and user."""
    return f"{team_id}:{channel_id}"


def is_personal(msg: InboundMessage) -> bool:
    """Whether a message was written in a 1:1 DM — the only place a person's own resources reach.
    A group DM is not one, however small (``InboundMessage.is_one_to_one``)."""
    return msg.is_one_to_one


def speaker_of(team_id: str, slack_user: str) -> Speaker:
    """The person who wrote a place's message, named as the account link would name them."""
    return Speaker(provider=PROVIDER, subject=slack_subject(team_id, slack_user))


@dataclass(frozen=True)
class PlaceRefused:
    """Why a place's message gets no turn: ``not_enabled`` (never enabled, or disabled since) or
    ``unavailable`` (the seam could not answer)."""

    reason: str


NOT_ENABLED = PlaceRefused("not_enabled")
UNAVAILABLE = PlaceRefused("unavailable")


async def place_principal(runtime, store: ThreadStore, team_id: str, channel_id: str) -> Principal | PlaceRefused:
    """The principal a place's turns run as, asked of the identity seam — or why there is none.

    The channel's own row is read first: a place this channel never enabled is not one, whatever the
    seam might answer for its identity (the no-auth hatch answers everything). Then the seam, which
    holds the disabled bit and the roles; and the two must agree on the account and the tenant."""
    place = await store.get_place(team_id, channel_id)
    if place is None:
        return NOT_ENABLED
    match await runtime.principal_for_identity(PLACE_PROVIDER, place_subject(team_id, channel_id)):
        case Resolved(principal=principal):
            pass
        case Absent():
            # Enabled here, but the account is gone (deleted from the directory): not admitted.
            return NOT_ENABLED
        case Rejected(status_code=403):
            return NOT_ENABLED
        case Rejected(detail=detail):
            logger.warning("Slack: identity unavailable for place %s: %s", channel_id, detail)
            return UNAVAILABLE
        case _:
            return UNAVAILABLE
    if not principal.is_place or (principal.tenant_key, principal.user_id) != (place.tenant_id, place.account_id):
        logger.warning("Slack: place %s resolved to an account its row does not name — refused", channel_id)
        return NOT_ENABLED
    return principal


__all__ = [
    "NOT_ENABLED",
    "PERSONAL_CHANNEL_TYPES",
    "PLACE_PROVIDER",
    "SHARED_CHANNEL_TYPES",
    "UNAVAILABLE",
    "PlaceRefused",
    "is_personal",
    "place_principal",
    "place_subject",
    "speaker_of",
]
