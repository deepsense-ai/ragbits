"""Conversation operations private to AgentRuntime.

Authorization, extension enrichment and persistence coordination live together here. Channels
and HTTP handlers use the runtime; the store and the atomic erasure transaction stay behind it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence

from rb2.db import Database

from rb2.history.blobs import RecordBlobStore
from rb2.history.retention import aerase_conversation

from .access import AccessPolicy
from .artifacts import blob_ref
from .events import USER_MESSAGE_EVENT
from .extension import Extension
from .hooks import TurnHooks
from .principal import Principal
from .store import AguiStore, Permission, owned_by

MAX_TITLE_LENGTH = 80  # also caps a turn's auto-title
USAGE_PROMPT_LENGTH = 200  # how much of a turn's user message a usage read carries
USAGE_CALL_KEYS = (
    "call_index",
    "agent_id",
    "provider",
    "model",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "cost_usd",
    "at",
    "duration_ms",
)


class InvalidConversationTitle(ValueError):
    """A rename's stripped title is empty or exceeds the title cap; safe to show to a caller."""


async def list_conversations(db: Database, principal: Principal, *, hooks: Sequence[tuple[str, TurnHooks]]) -> dict:
    tenant_id = principal.tenant_key
    owned = await AguiStore(db).alist_conversations(tenant_id, principal.user_id, allow_null_owner=principal.anonymous)

    def _summary(r: dict) -> dict:
        return {
            "conversation_id": r["conversation_id"],
            "title": r["title"],
            "sdk": r["sdk"],
            "channel": r.get("channel"),
            "status": r["status"],
            "created_at": r["created_at"].isoformat(),
            "updated_at": r["updated_at"].isoformat(),
            # An owner always has full reach and nothing to be notified about; a sharing
            # extension's rows carry the other three values, in the same shape.
            "owned": True,
            "shared_by": None,
            "permission": Permission.WRITE.value,
            "unseen": False,
        }

    payload = {"conversations": [_summary(r) for r in owned]}
    for _ext_id, hook in hooks:
        payload = await hook.augment_conversation_list(principal, db, payload)
    return payload


async def _readable(
    db: Database, principal: Principal, conversation_id: str, *, access: AccessPolicy
) -> tuple[dict, bool, Permission] | None:
    """The conversation row, whether ``principal`` owns it and what they may do — None when they
    may not read it, which is indistinguishable from a conversation that does not exist."""
    row = await AguiStore(db).aget_conversation(principal.tenant_key, conversation_id)
    if row is None:
        return None
    owned = owned_by(row["user_id"], principal.user_id, allow_null_owner=principal.anonymous)
    if principal.anonymous:
        # Sharing is off under the dev escape hatch, so no grant or link can legitimately
        # exist there; ownership is the whole answer (mirrors the list's skip).
        permission = Permission.WRITE if owned else Permission.NONE
    else:
        permission = await asyncio.to_thread(access.permission, db, principal, conversation_id, is_owner=owned)
    return (row, owned, permission) if permission.can_read else None


async def can_read(db: Database, principal: Principal, conversation_id: str, *, access: AccessPolicy) -> bool:
    """Whether ``principal`` may read the conversation — the gate ``read_conversation`` applies."""
    return await _readable(db, principal, conversation_id, access=access) is not None


async def conversation_activity(
    db: Database, principal: Principal, conversation_id: str, *, access: AccessPolicy
) -> dict | None:
    if (readable := await _readable(db, principal, conversation_id, access=access)) is None:
        return None
    row, _owned, _permission = readable
    return {"conversation_id": row["conversation_id"], "updated_at": row["updated_at"].isoformat()}


async def read_conversation_usage(
    db: Database, principal: Principal, conversation_id: str, *, access: AccessPolicy
) -> dict | None:
    """Every billed model call of one conversation, grouped by turn; ``None`` when ``principal``
    may not read it. A legacy compaction row (no ``purpose``, ``agent_id == "compaction"``)
    reports ``purpose: "compaction"``."""
    if await _readable(db, principal, conversation_id, access=access) is None:
        return None
    store = AguiStore(db)
    prompts: dict[int, str] = {}
    for row in await store.aload_events(principal.tenant_key, conversation_id):
        event = row["event"]
        if event.get("type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
            content = (event.get("value") or {}).get("content")
            if isinstance(content, str):
                prompts.setdefault(row["turn_index"], content[:USAGE_PROMPT_LENGTH])
    calls_by_turn: dict[int, list[dict]] = {}
    for row in await store.allm_calls(principal.tenant_key, conversation_id):
        purpose = row.get("purpose") or ("compaction" if row.get("agent_id") == "compaction" else None)
        calls_by_turn.setdefault(row["turn_index"], []).append(
            {key: row.get(key) for key in USAGE_CALL_KEYS} | {"purpose": purpose}
        )
    return {
        "conversation_id": conversation_id,
        "turns": [
            {
                "turn_index": index,
                "prompt": prompts.get(index),
                "calls": sorted(calls, key=lambda c: (c["at"] is None, c["at"] or "", c["call_index"])),
            }
            for index, calls in sorted(calls_by_turn.items())
        ],
    }


async def read_conversation(
    db: Database,
    principal: Principal,
    conversation_id: str,
    *,
    access: AccessPolicy,
    hooks: Sequence[tuple[str, TurnHooks]],
) -> dict | None:
    if (readable := await _readable(db, principal, conversation_id, access=access)) is None:
        return None
    row, owned, permission = readable
    event_rows = await AguiStore(db).aload_events(principal.tenant_key, conversation_id)

    turns: list[dict] = []
    by_index: dict[int, dict] = {}
    for event_row in event_rows:
        turn = by_index.get(event_row["turn_index"])
        if turn is None:
            turn = {"turn_index": event_row["turn_index"], "user": None, "events": []}
            by_index[event_row["turn_index"]] = turn
            turns.append(turn)
        event = event_row["event"]
        if event.get("type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
            turn["user"] = event.get("value")
        else:
            turn["events"].append(event)
    payload = {
        "conversation_id": row["conversation_id"],
        "title": row["title"],
        "sdk": row["sdk"],
        "channel": row.get("channel"),
        "status": row["status"],
        "owned": owned,
        "permission": permission.value,
        "turns": turns,
    }
    # Extension enrichment — e.g. rb2-feedback merges the owner's stored ratings in, so
    # replay shows the thumbs the user already gave.
    for _ext_id, hook in hooks:
        payload = await hook.augment_conversation(principal, db, payload)
    return payload


async def read_blob(
    db: Database, principal: Principal, blob_id: str, *, access: AccessPolicy
) -> tuple[bytes, str] | None:
    tenant_id = principal.tenant_key
    ref = blob_ref(blob_id)
    try:
        store = AguiStore(db)
        can_read = await store.aowns_blob(tenant_id, ref, principal.user_id, allow_null_owner=principal.anonymous)
        if not can_read and not principal.anonymous:
            can_read = await asyncio.to_thread(access.blob_is_visible, db, principal, ref)
        if not can_read:
            return None
        return await RecordBlobStore(db).aget(ref, tenant_id=tenant_id)
    except KeyError:
        return None


async def rename_conversation(db: Database, principal: Principal, conversation_id: str, title: str) -> dict | None:
    title = title.strip()
    if not title:
        raise InvalidConversationTitle("title must not be empty")
    if len(title) > MAX_TITLE_LENGTH:
        raise InvalidConversationTitle(f"title must be at most {MAX_TITLE_LENGTH} characters")
    renamed = await AguiStore(db).arename_conversation(
        principal.tenant_key, conversation_id, title, principal.user_id, allow_null_owner=principal.anonymous
    )
    if not renamed:
        return None
    return {"conversation_id": conversation_id, "title": title}


async def erase_conversation(
    db: Database,
    principal: Principal,
    conversation_id: str,
    *,
    usage: str,
    extensions: Mapping[str, Extension],
) -> bool:
    # The owner is immutable after the first turn. This unlocked authorization pre-check is
    # therefore sufficient: only existence can change before the transaction's own check,
    # in which case erasure returns conversation: 0. Never use share permissions to administer.
    row = await AguiStore(db).aget_conversation(principal.tenant_key, conversation_id)
    if row is None or not owned_by(row["user_id"], principal.user_id, allow_null_owner=principal.anonymous):
        return False
    counts = await aerase_conversation(
        db,
        principal.tenant_key,
        conversation_id,
        usage=usage,
        extension_erasers={ext.id: ext.on_erase for ext in extensions.values() if ext.on_erase is not None},
    )
    return bool(counts["conversation"])
