"""Pydantic AI codec + store.

Native records are ``ModelMessage`` objects serialized with ``pydantic_core.to_jsonable_python``
(after blob-dehydration); the codec maps each payload to a shared ``messages`` row. ``load_messages``
returns the raw payload list, which the runner rehydrates via
``ModelMessagesTypeAdapter.validate_python`` and passes back as ``message_history=``.
"""

from __future__ import annotations

from .base import HistoryStore, strip_nones


def _extract_text(payload: dict) -> str | None:
    out: list[str] = []
    for part in payload.get("parts", []):
        kind = part.get("part_kind")
        content = part.get("content")
        if kind == "text" and isinstance(content, str):
            out.append(content)
        elif kind == "user-prompt":
            if isinstance(content, str):
                out.append(content)
            elif isinstance(content, list):
                out.extend(c for c in content if isinstance(c, str))
    text = "\n".join(o for o in out if o)
    return text or None


def message_row(payload: dict) -> dict:
    """Codec: one ModelMessage payload -> one shared ``messages`` row.

    ``role`` is the message ``kind`` ('request' | 'response') — the normalisation the old
    ``v_transcript`` view did in SQL now happens here, at write time.
    """
    return {
        "native": payload,
        "native_id": payload.get("provider_response_id"),  # responses only; requests carry none
        "role": payload.get("kind"),
        "provider": payload.get("provider_name"),
        "model": payload.get("model_name"),
        "text_content": _extract_text(payload),
        "extras": strip_nones(
            {
                "run_id": payload.get("run_id"),
                "finish_reason": payload.get("finish_reason"),
            }
        ),
    }


class PydanticAIStore(HistoryStore):
    sdk = "pydantic_ai"

    def append_messages(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        payloads: list[dict],
        agent_ids: list[str | None] | None = None,
        sdk_version: str | None = None,
    ) -> int:
        """Append the turn's new ModelMessage payloads (already blob-dehydrated + JSON-able).
        Returns how many rows were actually written (idempotent on ``provider_response_id`` —
        see ``HistoryStore._append_message_rows``).

        ``agent_ids`` is an optional per-message parallel list (the agent handling the turn).
        """
        rows = [message_row(payload) for payload in payloads]
        return self._append_message_rows(tenant_id, conversation_id, turn_index, rows, agent_ids, sdk_version)

    def append_usage(
        self, tenant_id: str, conversation_id: str, turn_index: int, provider: str, model: str | None, usage: dict
    ) -> None:
        """Append one per-turn usage row (from res.usage — a RunUsage)."""
        self._append_turn(tenant_id, conversation_id, turn_index, provider, model, usage)

    def load_messages(self, tenant_id: str, conversation_id: str) -> list[dict]:
        """The conversation's raw ModelMessage payloads, ordered — rehydrate + pass as message_history."""
        return self.load_native(tenant_id, conversation_id)
