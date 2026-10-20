"""Per-user long-term memory for a served agent — a serve extension.

Durable facts about a person — a preference, how they work, a decision they made — kept per
``(tenant, user)``, encrypted at rest, injected into every one of their turns and grown by a
policy the application controls. Installing this distribution contributes the ``memory/*``
tables, the ``/api/memory`` routes, the ``features.memory`` announcement the panel mounts from,
the turn hooks that inject and extract, the ``memory.saved`` marker event and the panel itself.

**Memory is off until a cipher is configured**, and *enabled without one refuses to boot*::

    from rb2.memory import FernetMemoryCipher, MemoryPolicy, memory

    app.use(memory(cipher=FernetMemoryCipher(KEY), policy=MemoryPolicy(extractor=my_extractor)))

or, zero-config, ``RAGBITS_MEMORY_KEY=<fernet key>`` in the environment. ``RAGBITS_MEMORY_ENABLED=1``
with no key is a boot error: an entry is plaintext that lives indefinitely, so the framework
refuses to run a configuration that would write it that way. A database whose every record is
already codec-encrypted (ADR 0082) names :class:`NoMemoryCipher` explicitly.

Uninstalled or off: no hooks run, the capability hands the model nothing, the routes 404 and
the announcement is empty, so the panel never mounts.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rb2.core.extension import Extension
from rb2.history.config import load_env
from rb2.web.surface import WebSurface

from .cipher import FernetMemoryCipher, MemoryCipher, MemoryCipherError, NoMemoryCipher
from .hooks import (
    MEMORY_PROPOSED_EVENT,
    MEMORY_SAVED_EVENT,
    MemoryCapability,
    MemoryHooks,
    memory_proposed_event,
    memory_saved_event,
)
from .model import (
    MAX_CONTENT_CHARS,
    MEMORY_TTL,
    TYPE_DEFINITIONS,
    MemoryCandidate,
    MemoryEntry,
    MemoryLayer,
    MemoryProvenance,
    MemoryRefused,
    MemoryTurn,
    MemoryType,
    SavedMemory,
)
from .policy import NOTES_BLOCK, REMEMBERED_BLOCK, MemoryExtractor, MemoryPolicy, explicit_request_extractor
from .service import MemoryService, PreparedMemory
from .store import EXTENSION_ID, SCHEMA, MemoryStore, erase_conversation, erase_tenant

logger = logging.getLogger("serve")

#: Zero-config knobs: the key turns the feature on; the flag without a key is a boot error.
KEY_ENV = "RAGBITS_MEMORY_KEY"
ENABLED_ENV = "RAGBITS_MEMORY_ENABLED"


@dataclass
class MemoryExtension(Extension):
    """The memory extension, carrying the cipher and policy its routes and hooks share.

    The service is built lazily from whichever database a hook or a route is handed, because the
    extension object exists before the server opens its database (and the runtime snapshots
    ``hooks`` and ``capability`` when it is constructed, so they must exist then too). ``cipher``
    is ``None`` while the feature is off — the one fact every part checks.
    """

    cipher: MemoryCipher | None = None
    policy: MemoryPolicy = field(default_factory=MemoryPolicy)
    _service: MemoryService | None = field(default=None, repr=False)

    @property
    def enabled(self) -> bool:
        return self.cipher is not None

    def service_for(self, db: Any) -> MemoryService:
        """The service over ``db``; rebuilt when the database changes (a test that opens two)."""
        if self.cipher is None:
            raise RuntimeError("memory is not enabled: no cipher configured")
        if self._service is None or self._service.store.db is not db:
            self._service = MemoryService(MemoryStore(db, self.cipher), self.policy)
        return self._service

    async def accept_proposal(
        self,
        db: Any,
        *,
        tenant_id: str,
        user_id: str,
        conversation_id: str,
        user_text: str,
        channel_id: str,
        candidates: list[dict],
    ) -> list[str]:
        """Store what a person accepted from a ``memory.proposed`` event, by its payload — the seam a
        channel reaches this extension through without importing it (ADR 0179). Returns what landed,
        by content; validated and capped again inside :meth:`MemoryService.accept`."""
        turn = MemoryTurn(
            tenant_id=tenant_id,
            user_id=user_id,
            conversation_id=conversation_id,
            user_text=user_text,
            channel_id=channel_id,
        )
        accepted = [MemoryCandidate.from_payload(candidate) for candidate in candidates]
        return [saved.content for saved in await self.service_for(db).accept(turn, accepted)]


def _config(ext: MemoryExtension) -> dict:
    if not ext.enabled:
        return {}
    return {
        "enabled": True,
        "max_content_chars": ext.policy.max_content_chars,
        "types": [t.value for t in MemoryType],
        "inactive_after_days": ext.policy.inactive_after_days,
    }


def _build(*, cipher: MemoryCipher | None, policy: MemoryPolicy | None) -> MemoryExtension:
    from .router import router

    ext = MemoryExtension(
        id=EXTENSION_ID,
        schema=SCHEMA,
        on_erase=erase_conversation,
        on_tenant_erase=erase_tenant,
        routers=[router],
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
        cipher=cipher,
        policy=policy or MemoryPolicy(),
    )
    ext.config = lambda: _config(ext)
    ext.configure = lambda app: _configure(ext)
    if cipher is not None:
        ext.hooks = MemoryHooks(ext)
        ext.capability = MemoryCapability()
    return ext


def _configure(ext: MemoryExtension) -> None:
    if not ext.enabled:
        logger.info("[memory] installed but off: no cipher configured (set %s or app.use(memory(cipher=...)))", KEY_ENV)


def memory(*, cipher: MemoryCipher, policy: MemoryPolicy | None = None) -> MemoryExtension:
    """The app's declaration: ``app.use(memory(cipher=..., policy=...))``.

    The cipher is required by signature and checked by type: an application cannot enable
    memory and forget encryption, which is the guarantee the old startup assertion gave.
    """
    if not isinstance(cipher, MemoryCipher):
        raise ValueError(
            "memory needs a MemoryCipher — entries are plaintext that lives indefinitely, and the "
            "framework refuses to store them unencrypted. Pass FernetMemoryCipher(key), or "
            "NoMemoryCipher() only when the database itself encrypts every record (ADR 0082)."
        )
    return _build(cipher=cipher, policy=policy)


def extension() -> MemoryExtension:
    """The zero-config entry point: on with ``RAGBITS_MEMORY_KEY``, off without one, and a boot
    error for ``RAGBITS_MEMORY_ENABLED`` set with no key."""
    load_env()
    key = os.getenv(KEY_ENV)
    flagged = os.getenv(ENABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}
    if key:
        return memory(cipher=FernetMemoryCipher(key))
    if flagged:
        raise RuntimeError(
            f"{ENABLED_ENV} is set but {KEY_ENV} is not: memory entries would be stored as plaintext. "
            "Configure the key or unset the flag."
        )
    return _build(cipher=None, policy=None)


__all__ = [
    "ENABLED_ENV",
    "EXTENSION_ID",
    "KEY_ENV",
    "MAX_CONTENT_CHARS",
    "MEMORY_PROPOSED_EVENT",
    "MEMORY_SAVED_EVENT",
    "MEMORY_TTL",
    "NOTES_BLOCK",
    "REMEMBERED_BLOCK",
    "TYPE_DEFINITIONS",
    "FernetMemoryCipher",
    "MemoryCandidate",
    "MemoryCapability",
    "MemoryCipher",
    "MemoryCipherError",
    "MemoryEntry",
    "MemoryExtension",
    "MemoryExtractor",
    "MemoryHooks",
    "MemoryLayer",
    "MemoryPolicy",
    "MemoryProvenance",
    "MemoryRefused",
    "MemoryService",
    "MemoryStore",
    "MemoryTurn",
    "MemoryType",
    "NoMemoryCipher",
    "PreparedMemory",
    "SavedMemory",
    "explicit_request_extractor",
    "extension",
    "memory",
    "memory_proposed_event",
    "memory_saved_event",
]
