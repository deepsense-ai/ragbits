"""The app's cache, as context management uses it: spilled tool output and prepared summaries.

Context management keeps no store of its own. The app hands it the one cache it already runs, so
time limits, size bounds and the backend (process memory today, Valkey once there are replicas) are
decided in one place. Raw tool output lives only here, never in the database.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, SupportsFloat

TOOL_OUTPUT_COLLECTION = "ragbits_tool_output"


def conversation_key(tenant_id: str, conversation_id: str) -> str:
    """The cache key of a conversation: conversation ids are unique only within a tenant."""
    return f"{tenant_id}/{conversation_id}"


class TtlCache(Protocol):
    """A key-value cache with a time limit per key; ``py-key-value``'s ``AsyncKeyValue`` is one."""

    async def get(self, key: str, *, collection: str | None = None) -> dict[str, Any] | None: ...

    async def put(
        self, key: str, value: Mapping[str, Any], *, collection: str | None = None, ttl: SupportsFloat | None = None
    ) -> None: ...

    async def delete(self, key: str, *, collection: str | None = None) -> bool: ...


@dataclass(frozen=True)
class CacheOverflowStore:
    """A pydantic-ai-harness ``OverflowStore`` on the app's cache, private to one conversation.

    The handle the model sees is the harness's key; the cache key adds the tenant and conversation
    (``scope``), so a handle from another conversation reads nothing.
    """

    cache: TtlCache
    scope: str
    ttl_seconds: float

    async def write(self, key: str, data: bytes) -> str:
        value = {"data": base64.b64encode(data).decode("ascii")}
        await self.cache.put(self._key(key), value, collection=TOOL_OUTPUT_COLLECTION, ttl=self.ttl_seconds)
        return key

    async def read(self, handle: str) -> bytes:
        entry = await self.cache.get(self._key(handle), collection=TOOL_OUTPUT_COLLECTION)
        if entry is None:
            raise FileNotFoundError(f"tool output {handle!r} has expired")
        return base64.b64decode(entry["data"])

    def _key(self, handle: str) -> str:
        return f"{self.scope}/{handle}"
