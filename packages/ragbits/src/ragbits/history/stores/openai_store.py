"""OpenAI Agents SDK codec + store.

Native records are plain OpenAI Responses "input item" dicts (as produced by
``RunItem.to_input_item()`` / ``result.to_input_list()``). The codec maps each item to a shared
``messages`` row; ``load_items`` returns the raw item list, ready to feed straight back into
``Runner.run`` to continue the conversation.
"""

from __future__ import annotations

from .base import HistoryStore, strip_nones

_TEXT_PART_TYPES = ("output_text", "input_text", "text")


def _extract_text(item: dict) -> str | None:
    """Best-effort human-readable text for the denormalized ``text_content`` column."""
    content = item.get("content")
    if isinstance(content, str):
        return content or None
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in _TEXT_PART_TYPES:
                parts.append(part.get("text", ""))
        text = "\n".join(p for p in parts if p)
        return text or None
    if item.get("type") == "function_call_output":
        out = item.get("output")
        return out if isinstance(out, str) else None
    return None


def _columns(item: dict) -> dict:
    item_type = item.get("type") or ("message" if "role" in item else None)
    return {
        "item_type": item_type,
        "role": item.get("role"),
        "openai_item_id": item.get("id"),
        "call_id": item.get("call_id"),
        "tool_name": item.get("name"),
        "status": item.get("status"),
        "text_content": _extract_text(item),
    }


def message_row(item: dict) -> dict:
    """Codec: one native input-item dict -> one shared ``messages`` row."""
    col = _columns(item)
    return {
        "native": item,
        "native_id": col["openai_item_id"],  # Responses id (msg_/fc_/rs_...); NULL for user items
        "role": col["role"],
        "provider": "openai",
        "model": None,  # the Responses items don't carry the model; the turn/llm_calls rows do
        "text_content": col["text_content"],
        "extras": strip_nones(
            {
                "item_type": col["item_type"],
                "call_id": col["call_id"],
                "tool_name": col["tool_name"],
                "status": col["status"],
            }
        ),
    }


class OpenAIAgentsStore(HistoryStore):
    sdk = "openai_agents"

    def append_items(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        items: list[dict],
        agent_ids: list[str | None] | None = None,
        sdk_version: str | None = None,
    ) -> int:
        """Append the turn's new input-item dicts. Returns how many rows were actually written
        (idempotent on the OpenAI item id — see ``HistoryStore._append_message_rows``).

        ``agent_ids`` is an optional per-item parallel list (the agent that produced each item, from
        ``RunItem.agent``) — this is where handoffs show up; None entries are stored as NULL.
        """
        rows = [message_row(item) for item in items]
        return self._append_message_rows(tenant_id, conversation_id, turn_index, rows, agent_ids, sdk_version)

    def append_usage(
        self, tenant_id: str, conversation_id: str, turn_index: int, model: str | None, usage: dict
    ) -> None:
        """Append one per-turn usage row (from result.context_wrapper.usage)."""
        self._append_turn(tenant_id, conversation_id, turn_index, "openai", model, usage)

    def load_items(self, tenant_id: str, conversation_id: str) -> list[dict]:
        """The conversation's raw item list, ordered — feed straight back into Runner.run."""
        return self.load_native(tenant_id, conversation_id)
