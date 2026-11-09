"""Per-user long-term memory for a served agent — a serve extension.

Durable facts about a person — a preference, how they work, a decision they made — kept per
``(tenant, user)``, encrypted at rest, injected into every one of their turns and grown by a
policy the application controls. Installing this distribution contributes the ``memory/*``
tables, the ``/api/memory`` routes, the ``features.memory`` announcement the panel mounts from,
the turn hooks that inject and extract, the ``memory.saved`` marker event and the panel itself.

**Memory is off until a cipher is configured**, and *enabled without one refuses to boot*::

    from rb2.memory import FernetMemoryCipher, MemoryPolicy, memory

    app.use(memory(cipher=FernetMemoryCipher(KEY), policy=MemoryPolicy(extractor=my_extractor)))

A deployment that wants people to agree to each memory first declares its consent modes
(ADR 0191)::

    app.use(memory(cipher=..., consent_default=ConsentMode.ASK, consent_allowed=(ConsentMode.ASK, ConsentMode.AUTO)))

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
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from rb2.ext import WEB_CHANNEL_ID, Data, Erasure, Extension, Server, ServerContext, Turn, WebSurface
from rb2.ext.config import load_env

from .cipher import FernetMemoryCipher, MemoryCipher, MemoryCipherError, NoMemoryCipher
from .hooks import (
    MEMORY_PROPOSED_EVENT,
    MEMORY_SAVED_EVENT,
    MEMORY_WITHHELD_EVENT,
    MemoryCapability,
    MemoryHooks,
    memory_proposal_event,
    memory_proposed_event,
    memory_saved_event,
    memory_withheld_event,
)
from .model import (
    MAX_CONTENT_CHARS,
    MEMORY_TTL,
    PANEL_TYPES,
    TYPE_DEFINITIONS,
    ConsentMode,
    MemoryCandidate,
    MemoryConsent,
    MemoryEntry,
    MemoryLayer,
    MemoryProposal,
    MemoryProposalBusy,
    MemoryProposalGone,
    MemoryProvenance,
    MemoryRefused,
    MemoryScreenUnavailable,
    MemorySwitch,
    MemoryTurn,
    MemoryType,
    MemoryWithheld,
    SavedMemory,
    Screened,
    TurnMemories,
    Withheld,
    WithheldReason,
)
from .policy import (
    GROUP_TURN_BLOCK,
    NOTES_BLOCK,
    REMEMBERED_BLOCK,
    MemoryExtractor,
    MemoryPolicy,
    explicit_request_extractor,
)
from .service import MemoryService, PreparedMemory
from .store import EXTENSION_ID, SCHEMA, MemoryStore, erase_conversation, erase_tenant

logger = logging.getLogger("serve")

#: Zero-config knobs: the key turns the feature on; the flag without a key is a boot error.
KEY_ENV = "RAGBITS_MEMORY_KEY"
ENABLED_ENV = "RAGBITS_MEMORY_ENABLED"


class Memory:
    """The memory feature's live object: the cipher and policy its routes, hooks and channels
    share, and the extension's state (ADR 0256) — what a route reaches as
    ``ExtensionState("memory")`` and a channel as ``runtime.extension_state("memory")``.

    The service is built lazily from whichever database a hook or a route is handed, because this
    object exists before the server opens its database. ``cipher`` is ``None`` while the feature is
    off — the one fact every part checks.
    """

    def __init__(
        self,
        *,
        cipher: MemoryCipher | None = None,
        policy: MemoryPolicy | None = None,
        consent: MemoryConsent | None = None,
    ) -> None:
        self.cipher = cipher
        self.policy = policy or MemoryPolicy()
        self.consent = consent or MemoryConsent()
        self._service: MemoryService | None = None
        self._extension: Extension | None = None

    def as_extension(self) -> Extension:
        """The extension this feature produces — built once (ADR 0257)."""
        if self._extension is None:
            from .router import router

            feature = self

            @asynccontextmanager
            async def lifespan(ctx: ServerContext) -> AsyncIterator[Memory | None]:
                # Off, the feature has no state: its routes 404 and a channel finds nothing to call.
                yield feature if feature.enabled else None

            def configure(app: Any) -> None:
                if not feature.enabled:
                    logger.info(
                        "[memory] installed but off: no cipher configured (set %s or configure memory(cipher=...))",
                        KEY_ENV,
                    )

            self._extension = Extension(
                EXTENSION_ID,
                data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
                turn=Turn(hooks=MemoryHooks(feature), capability=MemoryCapability()) if feature.enabled else Turn(),
                server=Server(
                    routers=[router], lifespan=lifespan, config=lambda: _config(feature), configure=configure
                ),
                surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
            )
        return self._extension

    def __getattr__(self, name: str) -> Any:
        # Reading a part (``.hooks``, ``.routers``) falls through to the extension.
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.as_extension(), name)

    @property
    def enabled(self) -> bool:
        return self.cipher is not None

    def service_for(self, db: Any) -> MemoryService:
        """The service over ``db``; rebuilt when the database changes (a test that opens two)."""
        if self.cipher is None:
            raise RuntimeError("memory is not enabled: no cipher configured")
        if self._service is None or self._service.store.db is not db:
            self._service = MemoryService(MemoryStore(db, self.cipher), self.policy, self.consent)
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

    async def account_entries(
        self, db: Any, *, tenant_id: str, user_id: str, offset: int = 0, limit: int = 25, search: str = ""
    ) -> dict[str, Any]:
        """One account's corpus, newest first, as an operator's console reads it (ADR 0209) — the seam
        a channel reaches this extension through for a *place* it administers, having established
        from its own records that ``(tenant_id, user_id)`` is that place's account. Never asked for a
        person's: this extension cannot tell the two apart, and the caller is the one that can.
        ``search`` matches the content case-insensitively; ``total`` is the filtered count."""
        from .router import _payloads  # the web routes' own payload, so the two never drift

        service = self.service_for(db)
        entries = await service.store.alist(tenant_id, user_id)
        needle = search.strip().lower()
        if needle:
            entries = [entry for entry in entries if needle in entry.content.lower()]
        page = entries[offset : offset + limit]
        return {
            "entries": await _payloads(service, tenant_id, user_id, page),
            "total": len(entries),
            "offset": offset,
            "limit": limit,
        }

    async def forget_account_entry(self, db: Any, *, tenant_id: str, user_id: str, memory_id: str) -> bool:
        """Forget one entry of an account's corpus for an operator (ADR 0209) — the same write the
        owner's own *Forget* makes; ``False`` when there is no such entry."""
        return await self.service_for(db).store.adelete(tenant_id, user_id, memory_id)


def _config(feature: Memory) -> dict:
    if not feature.enabled:
        return {}
    return {
        "enabled": True,
        "max_content_chars": feature.policy.max_content_chars,
        "types": [t.value for t in MemoryType],
        "panel_types": [t.value for t in PANEL_TYPES],
        "type_lifetimes": {t.value: None if ttl is None else ttl.days for t, ttl in MEMORY_TTL.items()},
        "inactive_after_days": feature.policy.inactive_after_days,
        "consent": {
            "default": feature.consent.default.value,
            "allowed": [mode.value for mode in feature.consent.allowed],
        },
        "proposal_ttl_days": feature.policy.proposal_ttl_days,
    }


def _build(*, cipher: MemoryCipher | None, policy: MemoryPolicy | None, consent: MemoryConsent | None = None) -> Memory:
    return Memory(cipher=cipher, policy=policy, consent=consent)


def memory(
    *,
    cipher: MemoryCipher,
    policy: MemoryPolicy | None = None,
    consent_default: ConsentMode = ConsentMode.AUTO,
    consent_allowed: Sequence[ConsentMode] | None = None,
) -> Memory:
    """The app's configuration: ``app.configure([memory(cipher=..., policy=...)])``.

    The cipher is required by signature and checked by type: an application cannot enable
    memory and forget encryption, which is the guarantee the old startup assertion gave.

    ``consent_default`` is the consent mode a user starts in and ``consent_allowed`` the modes
    they may pick (just the default when omitted); the panel offers the choice only when there is
    more than one (ADR 0191). Raises :class:`ValueError` when the default is not allowed.
    """
    if not isinstance(cipher, MemoryCipher):
        raise ValueError(
            "memory needs a MemoryCipher — entries are plaintext that lives indefinitely, and the "
            "framework refuses to store them unencrypted. Pass FernetMemoryCipher(key), or "
            "NoMemoryCipher() only when the database itself encrypts every record (ADR 0082)."
        )
    allowed = tuple(consent_allowed) if consent_allowed is not None else (consent_default,)
    return _build(cipher=cipher, policy=policy, consent=MemoryConsent(default=consent_default, allowed=allowed))


def extension() -> Memory:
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


#: The name the feature object had while it subclassed ``Extension`` (before ADR 0257).
MemoryExtension = Memory


__all__ = [
    "ENABLED_ENV",
    "EXTENSION_ID",
    "GROUP_TURN_BLOCK",
    "KEY_ENV",
    "MAX_CONTENT_CHARS",
    "MEMORY_PROPOSED_EVENT",
    "MEMORY_SAVED_EVENT",
    "MEMORY_WITHHELD_EVENT",
    "MEMORY_TTL",
    "NOTES_BLOCK",
    "PANEL_TYPES",
    "REMEMBERED_BLOCK",
    "TYPE_DEFINITIONS",
    "ConsentMode",
    "FernetMemoryCipher",
    "MemoryCandidate",
    "MemoryCapability",
    "MemoryCipher",
    "MemoryCipherError",
    "MemoryConsent",
    "MemoryEntry",
    "Memory",
    "MemoryExtension",
    "MemoryExtractor",
    "MemoryHooks",
    "MemoryLayer",
    "MemoryPolicy",
    "MemoryProposal",
    "MemoryProposalBusy",
    "MemoryProposalGone",
    "MemoryProvenance",
    "MemoryRefused",
    "MemoryScreenUnavailable",
    "MemoryService",
    "MemoryStore",
    "MemorySwitch",
    "MemoryTurn",
    "MemoryType",
    "MemoryWithheld",
    "NoMemoryCipher",
    "PreparedMemory",
    "SavedMemory",
    "Screened",
    "TurnMemories",
    "Withheld",
    "WithheldReason",
    "explicit_request_extractor",
    "extension",
    "memory",
    "memory_proposal_event",
    "memory_proposed_event",
    "memory_saved_event",
    "memory_withheld_event",
]
