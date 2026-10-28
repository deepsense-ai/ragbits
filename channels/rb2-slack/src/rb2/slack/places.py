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

from rb2.auth import auth
from rb2.core.adapter import AppCut, MemoryStamp

from .account_link import PROVIDER, slack_subject
from .events import InboundMessage
from .operator_requests import place_enabled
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
    """Why a place's message gets no turn — each said differently in the thread (ADR 0207):

    - ``never_enabled`` — no operator enabled it (and the automatic policy did not, or may not);
    - ``disabled`` — it was enabled, and an operator disabled it since;
    - ``removed`` — its row is here but its account is gone from the directory, or names another;
    - ``missing_slack_scope`` — the automatic policy could not tell what kind of conversation this is,
      because the Slack app lacks a read scope (``detail`` names it);
    - ``unavailable`` — the identity seam could not answer."""

    reason: str
    detail: str | None = None


NEVER_ENABLED = PlaceRefused("never_enabled")
DISABLED = PlaceRefused("disabled")
REMOVED = PlaceRefused("removed")
UNAVAILABLE = PlaceRefused("unavailable")
#: Every refusal but ``unavailable`` means "not admitted here" — the name the earlier code used.
NOT_ENABLED = NEVER_ENABLED


async def place_principal(runtime, store: ThreadStore, team_id: str, channel_id: str) -> Principal | PlaceRefused:
    """The principal a place's turns run as, asked of the identity seam — or why there is none.

    The channel's own row is read first: a place this channel never enabled is not one, whatever the
    seam might answer for its identity (the no-auth hatch answers everything). Then the seam, which
    holds the disabled bit and the roles; and the two must agree on the account and the tenant."""
    place = await store.get_place(team_id, channel_id)
    if place is None:
        return NEVER_ENABLED
    match await runtime.principal_for_identity(PLACE_PROVIDER, place_subject(team_id, channel_id)):
        case Resolved(principal=principal):
            pass
        case Absent():
            # Enabled here, but the account is gone (deleted from the directory): not admitted.
            return REMOVED
        case Rejected(status_code=403):
            return DISABLED
        case Rejected(detail=detail):
            logger.warning("Slack: identity unavailable for place %s: %s", channel_id, detail)
            return UNAVAILABLE
        case _:
            return UNAVAILABLE
    if not principal.is_place or (principal.tenant_key, principal.user_id) != (place.tenant_id, place.account_id):
        logger.warning("Slack: place %s resolved to an account its row does not name — refused", channel_id)
        return REMOVED
    return principal


# --- the automatic policy (ADR 0207) ------------------------------------------------------------------

#: Who the place row says enabled an automatically created place — never an operator's subject.
AUTO_ACTOR = "slack:auto-enable"
#: The Slack conversation types the automatic policy creates places for: a public or a private
#: channel. A group DM is enabled by an operator only; a 1:1 DM is never a place.
AUTO_CHANNEL_TYPES = frozenset({"channel", "group"})
#: The scopes ``conversations.info`` needs, by what it is asked about.
INFO_SCOPES = ("channels:read", "groups:read", "mpim:read", "im:read")


@dataclass(frozen=True)
class SlackConversation:
    """What Slack says a conversation is, read with ``conversations.info``: its type (``channel``,
    ``group``, ``mpim``, ``im`` — ``None`` when Slack did not say), its name, whether people from
    another organisation share it (Slack Connect), and — when it could not be read — the scope the
    app is missing, or ``error``."""

    channel_type: str | None
    name: str | None = None
    external: bool = False
    missing_scope: str | None = None
    error: str | None = None


async def read_conversation(client, channel_id: str) -> SlackConversation:
    """``conversations.info`` for ``channel_id`` — the type decided by Slack's own flags, in the order
    that never mistakes a DM for a channel: ``is_im``, then ``is_mpim``, then ``is_private`` (a
    private channel, or an old-style group), then ``is_channel``. Anything else is unknown."""
    try:
        info = await client.web.conversations_info(channel=channel_id)
    except Exception as exc:  # slack_sdk raises SlackApiError carrying Slack's own answer
        response = getattr(exc, "response", None)
        error = _field(response, "error") or type(exc).__name__
        if error == "missing_scope":
            needed = _field(response, "needed") or ",".join(INFO_SCOPES)
            return SlackConversation(None, missing_scope=str(needed))
        return SlackConversation(None, error=str(error))
    found = _field(info, "channel") or {}
    if not isinstance(found, dict):
        return SlackConversation(None, error="malformed")
    if found.get("is_im"):
        kind: str | None = "im"
    elif found.get("is_mpim"):
        kind = "mpim"
    elif found.get("is_private") or found.get("is_group"):
        kind = "group"
    elif found.get("is_channel"):
        kind = "channel"
    else:
        kind = None
    name = found.get("name") if isinstance(found.get("name"), str) else None
    external = bool(found.get("is_ext_shared") or found.get("is_pending_ext_shared"))
    return SlackConversation(kind, name=name, external=external)


def _field(response, key: str):
    if response is None:
        return None
    try:
        return response.get(key)
    except AttributeError:
        return None


async def auto_enable(runtime, store: ThreadStore, settings, client, msg: InboundMessage) -> Principal | PlaceRefused:
    """Create the place a message was addressed in, once, and answer its principal (ADR 0207) — or
    why not. Called only for a message in a conversation with no place row, so nothing here ever
    re-enables, re-roles or resets a place: an operator's decision is a row, and a row ends the policy.

    The order is what keeps every retry right. Slack is asked what the conversation is (only a public
    or a private channel of this workspace, never a group DM, a DM or a Slack Connect channel); the
    channel's store records a claim with a creation key (two messages at once share it); the identity
    contributor creates the account only if none exists (``create_place_if_absent`` — never
    ``provision_place``, which re-enables); the row is written only if the claim still stands and no
    row was written meanwhile; and the principal is then resolved exactly as for a place an operator
    enabled, so a row and an account that disagree admit nobody."""
    if not settings.auto_enable_channels or settings.tenant is None or settings.place_role is None:
        return NEVER_ENABLED
    if msg.team_id != settings.team_id or msg.is_one_to_one or msg.is_group_dm:
        return NEVER_ENABLED
    if not runtime.creates_places:
        logger.warning("Slack: automatic places are on, but the identity extension cannot create places only once")
        return NEVER_ENABLED
    found = await read_conversation(client, msg.channel_id)
    if found.missing_scope is not None:
        logger.warning("Slack: conversations.info for %s needs %s", msg.channel_id, found.missing_scope)
        return PlaceRefused("missing_slack_scope", detail=found.missing_scope)
    if found.error is not None or found.channel_type not in AUTO_CHANNEL_TYPES or found.external:
        logger.info(
            "Slack: %s is not created automatically (type=%s external=%s error=%s)",
            msg.channel_id,
            found.channel_type,
            found.external,
            found.error,
        )
        return NEVER_ENABLED
    claim = await store.claim_place(
        msg.team_id,
        msg.channel_id,
        tenant_id=settings.tenant,
        channel_type=found.channel_type,
        name=found.name,
        requested_by=msg.user_id,
    )
    if claim is None:
        # A row appeared since the caller looked: whatever it says is the answer.
        return await place_principal(runtime, store, msg.team_id, msg.channel_id)
    if claim.tenant_id != settings.tenant:
        # A claim left by a configuration that trusted another tenant: never carried on under it. It
        # is given up; an account it may have made stays unadopted, for an operator to look at.
        logger.warning("Slack: a stale automatic claim for %s names another tenant — given up", msg.channel_id)
        await store.drop_claim(claim)
        return NEVER_ENABLED
    try:
        made = await runtime.create_place_if_absent(
            provider=PLACE_PROVIDER,
            subject=place_subject(msg.team_id, msg.channel_id),
            tenant_key=claim.tenant_id,
            name=found.name,
            roles=[settings.place_role],
            creation_key=claim.key,
        )
    except LinkRefused as refused:
        logger.warning("Slack: automatic place %s refused by the identity extension: %s", msg.channel_id, refused)
        await store.drop_claim(claim)
        return NEVER_ENABLED
    if not made.created:
        # An account this policy did not make — an operator's, from before: left exactly as it is.
        await store.drop_claim(claim)
        if await store.get_place(msg.team_id, msg.channel_id) is not None:
            return await place_principal(runtime, store, msg.team_id, msg.channel_id)
        logger.info("Slack: %s has a place account the policy did not create — left to an operator", msg.channel_id)
        return NEVER_ENABLED
    account = made.account
    if (
        account.kind != "place"
        or account.disabled
        or account.tenant_key != claim.tenant_id
        or (account.provider, account.subject) != (PLACE_PROVIDER, place_subject(msg.team_id, msg.channel_id))
    ):
        # Not the account this creation asked for: no row is written that would name it.
        logger.warning("Slack: automatic place %s came back inconsistent — not recorded", msg.channel_id)
        await store.drop_claim(claim)
        return NEVER_ENABLED
    place = await store.complete_place(claim, account_id=account.user_id, by=AUTO_ACTOR)
    if place is None:
        return NEVER_ENABLED
    if place.enabled_via == "auto" and place.account_id == made.account.user_id:
        logger.info("Slack: place %s created automatically on a message from %s", msg.channel_id, msg.user_id)
        await place_enabled(runtime, store, client, msg.team_id, msg.channel_id)
    return await place_principal(runtime, store, msg.team_id, msg.channel_id)


__all__ = [
    "AUTO_ACTOR",
    "DISABLED",
    "NEVER_ENABLED",
    "NOT_ENABLED",
    "REMOVED",
    "SlackConversation",
    "auto_enable",
    "read_conversation",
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
