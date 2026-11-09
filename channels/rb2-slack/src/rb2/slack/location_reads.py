"""What the console reads about one Slack location, and the one memory write it makes (ADR 0209).

Each answer is for the location's service account, resolved from the channel's records — the location
row this channel wrote when the location was enabled, and the account the identity seam names for it —
and never from anything the request says. That account's conversations and memory are shared by every
location assigned to it (ADR 0220), so these are all of them, not this channel's alone. A row and an
account that disagree (another account, another
tenant, a person's) answer nothing, so no read here can be steered at a person's conversations or
memory. A location that was only ever requested has none.

- **Conversations**: the location's conversation index — title, when, how many turns, who spoke and who
  started each — through the runtime's own owner-filtered listing and replay. Never a transcript:
  the console opens one through its conversation viewer, under its own permission.
- **Memory**: the location's memory corpus through rb2-memory's account seam, feature-detected and
  never imported; unavailable (not installed, off, switched off) is an answer, not an error.
- **Forget**: one entry of it, stamped with the operator.

The launcher gates each with its own console permission and signs each with its own token scope.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from rb2.ext import Principal
from rb2.ext.channel import AgentRuntime, ChannelActionRefused, LocationPage
from rb2.ext.identity import SERVICE_ACCOUNT

from .admin import _location_id, service_account_principal
from .config import SlackSettings
from .locations import LOCATION_PROVIDER, location_subject
from .memory import MEMORY_EXTENSION
from .store import Location, ThreadStore

logger = logging.getLogger("serve")

#: How many speakers one conversation row names at most.
_SPEAKERS_SHOWN = 8


@dataclass(frozen=True)
class _Resolved:
    location: Location
    principal: Principal


async def _resolved(runtime: AgentRuntime, settings: SlackSettings, location_id: str) -> _Resolved:
    """The location's row and its service account, agreeing — or a refusal naming why there is nothing."""
    channel_id = _location_id(location_id)
    location = await ThreadStore(runtime.db).get_location(settings.team_id, channel_id)
    if location is None:
        raise ChannelActionRefused("That location was never enabled here, so it has no conversations or memory.")
    subject = location_subject(settings.team_id, channel_id)
    account = await runtime.location_account(LOCATION_PROVIDER, subject)
    # Every field checked here, not trusted to the contributor: `location_account` is a seam another
    # identity extension may fill, and an answer naming a person or another account must never open
    # that account's conversations or memory. A disabled location is still
    # readable — an operator reviews what it holds while it is paused.
    if (
        account is None
        or account.kind != SERVICE_ACCOUNT
        or (account.user_id, account.tenant_key) != (location.account_id, location.tenant_id)
    ):
        raise ChannelActionRefused(
            "That location's service account is gone or does not match its record, so nothing is shown."
        )
    return _Resolved(location, service_account_principal(account))


async def conversations(runtime: AgentRuntime, settings: SlackSettings, location_id: str, page: LocationPage) -> dict:
    """The location's own conversations, newest activity first, one page — with turns and speakers."""
    found = await _resolved(runtime, settings, location_id)
    listed = await runtime.list_conversations(found.principal)
    # Owned rows only: a sharing extension's sections are someone else's conversations.
    owned = [row for row in listed.get("conversations", []) if row.get("owned")]
    rows = []
    for row in owned[page.offset : page.offset + page.limit]:
        rows.append(await _summary(runtime, found.principal, row))
    return {
        "location": found.location.channel_id,
        "tenant_id": found.principal.tenant_key,
        "conversations": rows,
        "total": len(owned),
        "offset": page.offset,
        "limit": page.limit,
    }


async def _summary(runtime: AgentRuntime, principal: Principal, row: dict) -> dict:
    """One conversation row: the listing's fields, and from its replay the turn count and who spoke
    — read as the location, which owns it; nothing of what was said leaves this function."""
    replay = await runtime.read_conversation(principal, row["conversation_id"]) or {}
    turns = replay.get("turns") or []
    speakers: list[str] = []
    for turn in turns:
        speaker = _speaker(turn)
        if speaker is not None and speaker not in speakers:
            speakers.append(speaker)
    return {
        "conversation_id": row["conversation_id"],
        "title": row.get("title"),
        "status": row.get("status"),
        "channel": row.get("channel"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "turns": len(turns),
        "started_by": speakers[0] if speakers else None,
        "speakers": speakers[:_SPEAKERS_SHOWN],
        "more_speakers": max(0, len(speakers) - _SPEAKERS_SHOWN),
    }


def _speaker(turn: dict) -> str | None:
    """How a turn's speaker is named: their display name where the channel recorded one, else the
    Slack user id of the ``<team>:<user>`` subject."""
    user = turn.get("user") or {}
    speaker = user.get("speaker") if isinstance(user, dict) else None
    if not isinstance(speaker, dict):
        return None
    name = speaker.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    subject = str(speaker.get("subject") or "")
    return subject.rpartition(":")[2] or None


def _memory(runtime: AgentRuntime) -> Any | None:
    extension = _memory_feature(runtime)
    if not callable(getattr(extension, "account_entries", None)) or not getattr(extension, "enabled", False):
        return None
    return extension


async def memory(runtime: AgentRuntime, settings: SlackSettings, location_id: str, page: LocationPage) -> dict:
    """What the location remembers, one page — or ``available: false`` with why, when memory is not on."""
    found = await _resolved(runtime, settings, location_id)
    extension = _memory(runtime)
    if extension is None:
        return {"available": False, "reason": "Memory is not installed or not configured on this server."}
    if not await runtime.feature_enabled(MEMORY_EXTENSION):
        return {"available": False, "reason": "Memory is switched off on this server."}
    answer = await extension.account_entries(
        runtime.db,
        tenant_id=found.principal.tenant_key,
        user_id=found.principal.user_id,
        offset=page.offset,
        limit=page.limit,
        search=page.search,
    )
    return {"available": True, "location": found.location.channel_id, **answer}


async def forget_memory(
    runtime: AgentRuntime, settings: SlackSettings, location_id: str, memory_id: str, by: str
) -> dict:
    """Forget one entry of the location's memory — the location's own, re-resolved now."""
    found = await _resolved(runtime, settings, location_id)
    extension = _memory(runtime)
    if extension is None or not await runtime.feature_enabled(MEMORY_EXTENSION):
        raise ChannelActionRefused("Memory is not on for this server, so there is nothing to forget.")
    forgotten = await extension.forget_account_entry(
        runtime.db, tenant_id=found.principal.tenant_key, user_id=found.principal.user_id, memory_id=memory_id
    )
    if not forgotten:
        raise ChannelActionRefused("That memory is already gone.")
    logger.info("Slack: a memory of location %s forgotten by %s", found.location.channel_id, by)
    return {"forgotten": True}


__all__ = ["conversations", "forget_memory", "memory"]


def _memory_feature(runtime: Any) -> Any:
    """The memory feature object: the extension's state while the server runs (ADR 0256), else the
    configured object the extension was produced from (ADR 0257)."""
    state = runtime.extension_state(MEMORY_EXTENSION)
    if state is not None:
        return state
    return getattr(runtime.extensions.get(MEMORY_EXTENSION), "source", None)
