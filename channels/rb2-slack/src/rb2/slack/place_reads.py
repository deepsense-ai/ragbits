"""What the console reads about one Slack place, and the one memory write it makes (ADR 0209).

Each answer is for the place's *own* account, resolved from the channel's records — the place row
this channel wrote when the place was enabled, and the account the identity seam names for it — and
never from anything the request says. A row and an account that disagree (another account, another
tenant, a person's) answer nothing, so no read here can be steered at a person's conversations or
memory. A place that was only ever requested has none.

- **Conversations**: the place's conversation index — title, when, how many turns, who spoke and who
  started each — through the runtime's own owner-filtered listing and replay. Never a transcript:
  the console opens one through its conversation viewer, under its own permission.
- **Memory**: the place's memory corpus through rb2-memory's account seam, feature-detected and
  never imported; unavailable (not installed, off, switched off) is an answer, not an error.
- **Forget**: one entry of it, stamped with the operator.

The launcher gates each with its own console permission and signs each with its own token scope.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from rb2.core.channel import ChannelActionRefused, PlacePage
from rb2.core.principal import PLACE, Principal
from rb2.core.runtime import AgentRuntime

from .admin import _place_id, place_principal_of
from .config import SlackSettings
from .memory import MEMORY_EXTENSION
from .places import PLACE_PROVIDER, place_subject
from .store import Place, ThreadStore

logger = logging.getLogger("serve")

#: How many speakers one conversation row names at most.
_SPEAKERS_SHOWN = 8


@dataclass(frozen=True)
class _Resolved:
    place: Place
    principal: Principal


async def _resolved(runtime: AgentRuntime, settings: SlackSettings, place_id: str) -> _Resolved:
    """The place's row and its own account, agreeing — or a refusal naming why there is nothing."""
    channel_id = _place_id(place_id)
    place = await ThreadStore(runtime.db).get_place(settings.team_id, channel_id)
    if place is None:
        raise ChannelActionRefused("That place was never enabled here, so it has no conversations or memory.")
    subject = place_subject(settings.team_id, channel_id)
    account = await runtime.place_account(PLACE_PROVIDER, subject)
    # Every field checked here, not trusted to the contributor: `place_account` is a seam another
    # identity extension may fill, and an answer naming a person, another identity or another
    # account must never open that account's conversations or memory. A disabled place is still
    # readable — an operator reviews what it holds while it is paused.
    if (
        account is None
        or account.kind != PLACE
        or (account.provider, account.subject) != (PLACE_PROVIDER, subject)
        or (account.user_id, account.tenant_key) != (place.account_id, place.tenant_id)
    ):
        raise ChannelActionRefused("That place's account is gone or does not match its record, so nothing is shown.")
    return _Resolved(place, place_principal_of(account))


async def conversations(runtime: AgentRuntime, settings: SlackSettings, place_id: str, page: PlacePage) -> dict:
    """The place's own conversations, newest activity first, one page — with turns and speakers."""
    found = await _resolved(runtime, settings, place_id)
    listed = await runtime.list_conversations(found.principal)
    # Owned rows only: a sharing extension's sections are someone else's conversations.
    owned = [row for row in listed.get("conversations", []) if row.get("owned")]
    rows = []
    for row in owned[page.offset : page.offset + page.limit]:
        rows.append(await _summary(runtime, found.principal, row))
    return {
        "place": found.place.channel_id,
        "tenant_id": found.principal.tenant_key,
        "conversations": rows,
        "total": len(owned),
        "offset": page.offset,
        "limit": page.limit,
    }


async def _summary(runtime: AgentRuntime, principal: Principal, row: dict) -> dict:
    """One conversation row: the listing's fields, and from its replay the turn count and who spoke
    — read as the place, which owns it; nothing of what was said leaves this function."""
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
    extension = runtime.extensions.get(MEMORY_EXTENSION)
    if not callable(getattr(extension, "account_entries", None)) or not getattr(extension, "enabled", False):
        return None
    return extension


async def memory(runtime: AgentRuntime, settings: SlackSettings, place_id: str, page: PlacePage) -> dict:
    """What the place remembers, one page — or ``available: false`` with why, when memory is not on."""
    found = await _resolved(runtime, settings, place_id)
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
    return {"available": True, "place": found.place.channel_id, **answer}


async def forget_memory(runtime: AgentRuntime, settings: SlackSettings, place_id: str, memory_id: str, by: str) -> dict:
    """Forget one entry of the place's memory — the place's own, re-resolved now."""
    found = await _resolved(runtime, settings, place_id)
    extension = _memory(runtime)
    if extension is None or not await runtime.feature_enabled(MEMORY_EXTENSION):
        raise ChannelActionRefused("Memory is not on for this server, so there is nothing to forget.")
    forgotten = await extension.forget_account_entry(
        runtime.db, tenant_id=found.principal.tenant_key, user_id=found.principal.user_id, memory_id=memory_id
    )
    if not forgotten:
        raise ChannelActionRefused("That memory is already gone.")
    logger.info("Slack: a memory of place %s forgotten by %s", found.place.channel_id, by)
    return {"forgotten": True}


__all__ = ["conversations", "forget_memory", "memory"]
