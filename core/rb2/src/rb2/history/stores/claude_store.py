"""Claude Agent SDK codec + store.

The runner serializes each yielded message with ``dataclasses.asdict`` and tags it with a ``role``
(the message class name); the codec maps each record to a shared ``messages`` row. Continuation is by
the SDK-native ``session_id`` (stored on the conversation row and replayed via ``options.resume``),
not by feeding a history list back in — so there is no replay loader here, only the inherited
transcript reader for display/audit.
"""

from __future__ import annotations

import uuid as uuid_mod

from .base import HistoryStore, strip_nones


def _as_uuid(value: object) -> uuid_mod.UUID | None:
    if not value:
        return None
    try:
        return uuid_mod.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _extract_text(raw: dict) -> str | None:
    content = raw.get("content")
    if isinstance(content, str):
        return content or None
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("text")]
        text = "\n".join(p for p in parts if p)
        if text:
            return text
    result = raw.get("result")  # ResultMessage carries the final answer here
    return result if isinstance(result, str) and result else None


def message_row(record: dict) -> dict:
    """Codec: one streamed-message record ({"role": <class name>, "raw": asdict(msg)}) -> one row."""
    raw = record["raw"]
    msg_uuid = _as_uuid(raw.get("uuid"))
    return {
        "native": raw,
        "native_id": str(msg_uuid) if msg_uuid else None,  # stable per-message id (assistant/user)
        "role": record.get("role"),
        "provider": "anthropic",
        "model": raw.get("model"),
        "text_content": _extract_text(raw),
        "extras": strip_nones(
            {
                "subtype": raw.get("subtype"),
                "message_id": raw.get("message_id"),
                "parent_tool_use_id": raw.get("parent_tool_use_id"),
                "stop_reason": raw.get("stop_reason"),
                "session_id": raw.get("session_id"),
            }
        ),
    }


class ClaudeAgentStore(HistoryStore):
    sdk = "claude_agent"

    def append_messages(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        records: list[dict],
        agent_ids: list[str | None] | None = None,
        sdk_version: str | None = None,
    ) -> int:
        """Append the turn's messages. Returns how many rows were actually written (idempotent on
        the SDK's per-message uuid — see ``HistoryStore._append_message_rows``).

        ``agent_ids`` is an optional per-record parallel list (the agent handling the turn); subagent
        linkage is additionally available via each row's ``extras->>'parent_tool_use_id'``.
        """
        rows = [message_row(record) for record in records]
        return self._append_message_rows(tenant_id, conversation_id, turn_index, rows, agent_ids, sdk_version)

    def append_usage(
        self, tenant_id: str, conversation_id: str, turn_index: int, model: str | None, usage: dict
    ) -> None:
        """Append one per-turn usage/cost row (from the authoritative ResultMessage)."""
        self._append_turn(tenant_id, conversation_id, turn_index, "anthropic", model, usage)
