"""Conversation operations private to AgentRuntime.

Authorization, extension enrichment and persistence coordination live together here. Channels
and HTTP handlers use the runtime; the store and the atomic erasure transaction stay behind it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence

from rb2.db import Database

from rb2.history.blobs import RecordBlobStore
from rb2.history.retention import (
    DependentConversation,
    DependentOwnership,
    DependentsFinder,
    aerase_conversation,
    child_conversations,
    find_dependents,
)

from .access import AccessPolicy
from .artifacts import blob_ref
from .events import USER_MESSAGE_EVENT, read_turn
from .extension import ConversationReads, Extension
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


def _hold_read_only(row: dict, read_only_sdks: frozenset[str]) -> None:
    """Report a conversation pinned to a reserved sdk as ``read``, whoever holds it (ADR 0185): the
    runtime refuses every turn there, so ``write`` would offer a composer the server refuses. Applied
    after the extension hooks, so it holds for every row they add and whichever of them is switched off."""
    if row.get("sdk") in read_only_sdks and row.get("permission") == Permission.WRITE.value:
        row["permission"] = Permission.READ.value


async def list_conversations(
    db: Database,
    principal: Principal,
    *,
    hooks: Sequence[tuple[str, ConversationReads]],
    read_only_sdks: frozenset[str] = frozenset(),
) -> dict:
    tenant_id = principal.tenant_key
    owned = await AguiStore(db).alist_conversations(tenant_id, principal.user_id, allow_null_owner=principal.anonymous)

    def _summary(r: dict) -> dict:
        return {
            "conversation_id": r["conversation_id"],
            "title": r["title"],
            "sdk": r["sdk"],
            "channel": r.get("channel"),
            "status": r["status"],
            # The conversation this one was started from (ADR 0261), or None. It may name a
            # conversation erased since, or one the listing does not carry: a client lists such a
            # row top-level.
            "parent_conversation_id": r.get("parent_conversation_id"),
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
    for row in payload.get("conversations", []):
        _hold_read_only(row, read_only_sdks)
    for section in payload.get("sections", []):
        for row in section.get("conversations", []):
            _hold_read_only(row, read_only_sdks)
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
    """Every billed model call of one conversation, grouped by turn; ``None`` unless ``principal``
    owns it — what a conversation cost is its owner's, not part of what a share hands over
    (ADR 0216). A legacy compaction row (no ``purpose``, ``agent_id == "compaction"``) reports
    ``purpose: "compaction"``."""
    readable = await _readable(db, principal, conversation_id, access=access)
    if readable is None or not readable[1]:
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
    hooks: Sequence[tuple[str, ConversationReads]],
    read_only_sdks: frozenset[str] = frozenset(),
) -> dict | None:
    if (readable := await _readable(db, principal, conversation_id, access=access)) is None:
        return None
    row, owned, permission = readable
    event_rows = await AguiStore(db).aload_events(principal.tenant_key, conversation_id)

    by_index: dict[int, list[dict]] = {}
    for event_row in event_rows:
        by_index.setdefault(event_row["turn_index"], []).append(event_row["event"])
    turns = [read_turn(index, events) for index, events in by_index.items()]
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
    _hold_read_only(payload, read_only_sdks)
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
    dependents_fingerprint: str | None = None,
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
        # The fingerprint is the opt-in: only a set the owner was shown is ever taken along.
        dependent_finders=_dependent_finders(extensions) if dependents_fingerprint is not None else None,
        dependents_owned=_owned_by(principal),
        dependents_fingerprint=dependents_fingerprint,
    )
    return bool(counts["conversation"])


#: The key core's own finder goes under, beside the extensions' ids. The keys only tell the finders
#: apart; this one is no extension's id.
_CORE_FINDER = "@core/children"


def _dependent_finders(extensions: Mapping[str, Extension]) -> dict[str, DependentsFinder]:
    # A conversation's children are offered like any extension's derived conversations (ADR 0261),
    # first, so a child an extension also names keeps core's kind.
    finders: dict[str, DependentsFinder] = {_CORE_FINDER: child_conversations}
    finders.update({ext.id: ext.dependents for ext in extensions.values() if ext.dependents is not None})
    return finders


def _owned_by(principal: Principal) -> DependentOwnership:
    # A dependent is the caller's on exactly the terms the source is: the same ownership rule the
    # owner-only routes use, so an anonymous caller's ownerless rows count as theirs too.
    return lambda user_id: owned_by(user_id, principal.user_id, allow_null_owner=principal.anonymous)


async def conversation_dependents(
    db: Database, principal: Principal, conversation_id: str, *, extensions: Mapping[str, Extension]
) -> list[DependentConversation] | None:
    """What erasing this conversation could take along, for the owner to choose about. ``None``
    for a conversation the caller does not own (a share never administers), like every owner-only
    route; read-only, and the erase re-resolves the same hooks itself, in its own transaction.
    Raises ``ErasureRefused`` exactly when the erase would, so the owner is told before choosing."""
    row = await AguiStore(db).aget_conversation(principal.tenant_key, conversation_id)
    if row is None or not owned_by(row["user_id"], principal.user_id, allow_null_owner=principal.anonymous):
        return None
    finders = _dependent_finders(extensions)
    return await db.aread(
        lambda view: find_dependents(view, principal.tenant_key, conversation_id, finders, owned=_owned_by(principal))
    )
