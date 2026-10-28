"""``StaticApiKeyResolver`` — a ``CredentialResolver`` for tools that authenticate with one
project-level secret (e.g. Google Maps' API keys) instead of a per-user OAuth2 grant.

Deliberately does *not* implement ``Connectable``: there is no consent screen, no grant row, no
"Connect" button — the connection is either configured (the env var is set) or it silently doesn't
exist for this user. This is the proof that a credential shape entirely unlike OAuth2 slots into the
framework as one small class, same as ``OAuth2Resolver`` does for the interactive case.
"""

from __future__ import annotations

import os

from .base import ConnectionGrant
from .store import ConnectionGrantStore


class StaticApiKeyResolver:
    """Reads one env var and hands it back as the credential — no grant, no store, no route."""

    #: One project key for everyone: a place holds it only where an operator bound it (ADR 0202).
    credential_scope = "shared"

    def __init__(self, *, env_var: str) -> None:
        self._env_var = env_var

    def configured(self) -> bool:
        """Whether the variable is set — what a console listing asks instead of resolving (ADR 0211)."""
        return bool(os.getenv(self._env_var))

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        # Unused (never a grant row to key), but every user shares the same server-side key, so the
        # tenant is the more honest answer if anything ever inspects it.
        return tenant_id

    async def resolve(
        self,
        grant: ConnectionGrant | None,
        *,
        store: ConnectionGrantStore,
        scope_key: str,
        connection_id: str,
    ) -> str | None:
        return os.getenv(self._env_var) or None
