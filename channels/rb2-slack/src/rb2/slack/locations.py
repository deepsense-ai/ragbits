"""Shared locations: a Slack channel or group DM that executes as a service account (ADR 0197, ADR 0220).

Where a message is decides whose turn it is. A **1:1 DM** is one person: the Slack user is resolved
through their account link, and the turn runs as them — their connections, their memory, their roles
(ADR 0186). Anywhere else is a **location**: more than one person reads the thread, so nobody's own
resources may be reached from it. A location is admitted only when an administrator enabled it
(``admin.py``), which assigned it to a service account through the identity seam — no address, no
sign-in, roles and grants of its own, in the one tenant the workspace is bound to
(``SlackSettings.tenant``). Its turns run as that account, and the person who wrote the message rides
beside it as the turn's :class:`~rb2.core.principal.Speaker`, recorded and never consulted for
access. People in an enabled location need no account link: they are speakers, not principals.

One service account may serve many locations, and they then share everything it holds: roles, grants,
connections, memory and conversations. So what is said in one is within reach of the agent in the
others; an operator who wants a channel kept apart gives it an account of its own. A location's own
switch is its row's ``disabled``; the account's disabled bit stops all of its locations.

A group DM is a location too, and admitted the same way. Treating it as a person's would hand the first
speaker's credentials and memory to everyone else in it; treating it as unaddressable would make a
private room the one place the bot cannot be asked. An administrator enables one like a channel, from
the console's list of locations where someone asked.

A location's identity is ``slack-location`` / ``<team>:<channel>`` — workspace-qualified, because a
channel id is unique only within its workspace, and named under a provider no person's link can use.
The channel vouches for nothing here either: it presents the identity, the seam answers the
principal, and the location row this channel wrote when it was enabled must name the same account in
the same tenant, or nobody is admitted.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from rb2.ext import Principal
from rb2.ext.identity import SERVICE_ACCOUNT, Absent, LinkRefused, Rejected, Resolved, Speaker

from .account_link import PROVIDER, slack_subject
from .config import NewLocation, default_service_account_for
from .events import InboundMessage
from .operator_requests import location_enabled
from .store import EXTENSION_ID, ThreadStore

logger = logging.getLogger("serve")

#: The identity provider a location's service account is resolved under — never one a person links through.
LOCATION_PROVIDER = f"{EXTENSION_ID}-location"

#: Slack's channel types. ``im`` is the one personal location; the rest are shared.
PERSONAL_CHANNEL_TYPES = frozenset({"im"})
SHARED_CHANNEL_TYPES = frozenset({"channel", "group", "mpim"})


def location_subject(team_id: str, channel_id: str) -> str:
    """A location's identity subject — the workspace and the channel, as a person's is workspace and user."""
    return f"{team_id}:{channel_id}"


def is_personal(msg: InboundMessage) -> bool:
    """Whether a message was written in a 1:1 DM — the only place a person's own resources reach.
    A group DM is not one, however small (``InboundMessage.is_one_to_one``)."""
    return msg.is_one_to_one


def speaker_of(team_id: str, slack_user: str) -> Speaker:
    """The person who wrote a location's message, named as the account link would name them."""
    return Speaker(provider=PROVIDER, subject=slack_subject(team_id, slack_user))


@dataclass(frozen=True)
class LocationRefused:
    """Why a location's message gets no turn — each said differently in the thread (ADR 0207):

    - ``never_enabled`` — no operator enabled it (and the automatic policy did not, or may not);
    - ``disabled`` — it was enabled, and an operator disabled it or its service account since;
    - ``removed`` — its row is here but its service account is gone, or names another;
    - ``missing_slack_scope`` — the automatic policy could not tell what kind of conversation this is,
      because the Slack app lacks a read scope (``detail`` names it);
    - ``unavailable`` — the identity seam could not answer."""

    reason: str
    detail: str | None = None


NEVER_ENABLED = LocationRefused("never_enabled")
DISABLED = LocationRefused("disabled")
REMOVED = LocationRefused("removed")
UNAVAILABLE = LocationRefused("unavailable")
#: Every refusal but ``unavailable`` means "not admitted here" — the name the earlier code used.
NOT_ENABLED = NEVER_ENABLED


async def location_principal(runtime, store: ThreadStore, team_id: str, channel_id: str) -> Principal | LocationRefused:
    """The principal a location's turns run as, asked of the identity seam — or why there is none.

    The channel's own row is read first: a location this channel never enabled is not one, whatever the
    seam might answer for its identity (the no-auth hatch answers everything), and one switched off
    here runs nothing while its account goes on serving others. Then the seam, which holds the
    account's disabled bit and roles; and the two must agree on the account and the tenant."""
    location = await store.get_location(team_id, channel_id)
    if location is None:
        return NEVER_ENABLED
    if location.disabled:
        return DISABLED
    match await runtime.principal_for_identity(LOCATION_PROVIDER, location_subject(team_id, channel_id)):
        case Resolved(principal=principal):
            pass
        case Absent():
            # Enabled here, but the account is gone (deleted from the directory): not admitted.
            return REMOVED
        case Rejected(status_code=403):
            return DISABLED
        case Rejected(detail=detail):
            logger.warning("Slack: identity unavailable for location %s: %s", channel_id, detail)
            return UNAVAILABLE
        case _:
            return UNAVAILABLE
    if not principal.is_service_account or (principal.tenant_key, principal.user_id) != (
        location.tenant_id,
        location.account_id,
    ):
        logger.warning("Slack: location %s resolved to an account its row does not name — refused", channel_id)
        return REMOVED
    return principal


# --- the automatic policy (ADR 0207) ------------------------------------------------------------------

#: Who the location row says enabled an automatically created location — never an operator's subject.
AUTO_ACTOR = "slack:auto-enable"
#: What a service account this channel creates records as its creator (ADR 0223): the policy on an
#: incoming message, or an operator's action in the console.
AUTOMATIC_ORIGIN_SOURCE = "slack-location-auto-create"
MANUAL_ORIGIN_SOURCE = "slack-location-console"
#: The Slack conversation types the automatic policy creates locations for: a public or a private
#: channel, and — with ``auto_enable_group_dms`` — a group DM. A 1:1 DM is never a location.
AUTO_CHANNEL_TYPES = frozenset({"channel", "group"})
AUTO_GROUP_DM_TYPES = frozenset({"mpim"})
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


async def auto_enable(
    runtime, store: ThreadStore, settings, client, msg: InboundMessage
) -> Principal | LocationRefused:
    """Create the location a message was addressed in, once, and answer its principal (ADR 0207) — or
    why not. Called only for a message in a conversation with no location row, so nothing here ever
    re-enables, re-roles or resets a location: an operator's decision is a row, and a row ends the policy.

    The order is what keeps every retry right. Slack is asked what the conversation is (only a public
    or a private channel of this workspace, or a group DM where that is on — never a DM or a Slack Connect
    channel); the
    channel's store records a claim with a creation key (two messages at once share it); the identity
    contributor assigns the location to the default service account only if it has no assignment
    (``create_location_if_absent`` — never ``provision_location``, which moves one); the row is written
    only if the claim still stands and no row was written meanwhile; and the principal is then resolved
    exactly as for a location an operator
    enabled, so a row and an account that disagree admit nobody."""
    if not settings.creates_locations or settings.tenant is None or settings.service_account_role is None:
        return NEVER_ENABLED
    if msg.team_id != settings.team_id or msg.is_one_to_one:
        return NEVER_ENABLED
    if not (settings.auto_enable_group_dms if msg.is_group_dm else settings.auto_enable_channels):
        return NEVER_ENABLED
    kinds = AUTO_GROUP_DM_TYPES if msg.is_group_dm else AUTO_CHANNEL_TYPES
    if not runtime.creates_locations:
        logger.warning(
            "Slack: automatic locations are on, but the identity extension cannot create locations only once"
        )
        return NEVER_ENABLED
    found = await read_conversation(client, msg.channel_id)
    if found.missing_scope is not None:
        logger.warning("Slack: conversations.info for %s needs %s", msg.channel_id, found.missing_scope)
        return LocationRefused("missing_slack_scope", detail=found.missing_scope)
    if found.error is not None or found.channel_type not in kinds or found.external:
        logger.info(
            "Slack: %s is not created automatically (type=%s external=%s error=%s)",
            msg.channel_id,
            found.channel_type,
            found.external,
            found.error,
        )
        return NEVER_ENABLED
    claim = await store.claim_location(
        msg.team_id,
        msg.channel_id,
        tenant_id=settings.tenant,
        channel_type=found.channel_type,
        name=found.name,
        requested_by=msg.user_id,
    )
    if claim is None:
        # A row appeared since the caller looked: whatever it says is the answer.
        return await location_principal(runtime, store, msg.team_id, msg.channel_id)
    if claim.tenant_id != settings.tenant:
        # A claim left by a configuration that trusted another tenant: never carried on under it. It
        # is given up; an account it may have made stays unadopted, for an operator to look at.
        logger.warning("Slack: a stale automatic claim for %s names another tenant — given up", msg.channel_id)
        await store.drop_claim(claim)
        return NEVER_ENABLED
    try:
        service_account = await default_service_account_for(
            settings, NewLocation(msg.team_id, msg.channel_id, found.channel_type, found.name)
        )
    except Exception:
        # A project's own factory failed or answered no name: nothing is enabled, and the next message
        # may try again.
        logger.warning("Slack: no default service account for %s", msg.channel_id, exc_info=True)
        await store.drop_claim(claim)
        return NEVER_ENABLED
    try:
        made = await runtime.create_location_if_absent(
            provider=LOCATION_PROVIDER,
            subject=location_subject(msg.team_id, msg.channel_id),
            tenant_key=claim.tenant_id,
            service_account=service_account,
            roles=[settings.service_account_role],
            creation_key=claim.key,
            origin_source=AUTOMATIC_ORIGIN_SOURCE,
        )
    except LinkRefused as refused:
        logger.warning("Slack: automatic location %s refused by the identity extension: %s", msg.channel_id, refused)
        await store.drop_claim(claim)
        return NEVER_ENABLED
    if not made.created:
        # An account this policy did not make — an operator's, from before: left exactly as it is.
        await store.drop_claim(claim)
        if await store.get_location(msg.team_id, msg.channel_id) is not None:
            return await location_principal(runtime, store, msg.team_id, msg.channel_id)
        logger.info("Slack: %s has an assignment the policy did not make — left to an operator", msg.channel_id)
        return NEVER_ENABLED
    account = made.account
    if account.kind != SERVICE_ACCOUNT or account.disabled or account.tenant_key != claim.tenant_id:
        # Not the account this creation asked for: no row is written that would name it.
        logger.warning("Slack: automatic location %s came back inconsistent — not recorded", msg.channel_id)
        await store.drop_claim(claim)
        return NEVER_ENABLED
    location = await store.complete_location(claim, account_id=account.user_id, by=AUTO_ACTOR)
    if location is None:
        return NEVER_ENABLED
    if location.enabled_via == "auto" and location.account_id == made.account.user_id:
        logger.info("Slack: location %s created automatically on a message from %s", msg.channel_id, msg.user_id)
        await location_enabled(runtime, store, client, msg.team_id, msg.channel_id)
    return await location_principal(runtime, store, msg.team_id, msg.channel_id)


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
    "LOCATION_PROVIDER",
    "SHARED_CHANNEL_TYPES",
    "UNAVAILABLE",
    "LocationRefused",
    "is_personal",
    "location_principal",
    "location_subject",
    "speaker_of",
]
