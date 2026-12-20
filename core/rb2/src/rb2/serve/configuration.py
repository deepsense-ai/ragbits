"""Resolve one application's extension configuration before acquiring any resources.

The HTTP factory and RagbitsApp share this path. Explicit extension maps keep their historical
meaning (an exact set); discovery applies app overrides and disable switches. An app built with
``create_app(discover_extensions=False)`` starts from its own declarations instead of the installed
factories, and the same disable switches apply. Stateful extension
objects are configured once per build, before identity, schemas, feature config or channels read
any of their parts.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rb2.core.adapter import AgentAdapter
from rb2.core.extension import (
    Extension,
    discover_extensions,
    installed_channel_ids,
    normalize_extensions,
    resolve_identity,
    warn_unknown_surfaces,
)
from rb2.core.identity import IdentityContribution, IdentityProvider, LinkedIdentities, UserDirectory
from rb2.core.registration import validate_adapter_names, validate_reserved_names
from rb2.core.runtime import AgentRuntime
from rb2.core.schemas import installed_schemas, schema_owners
from rb2.db import Database, Schema

from .adapters import resolve_adapters
from .identity import LauncherIdentityProvider, NoAuthProvider, no_auth_enabled

if TYPE_CHECKING:
    from .application import RagbitsApp


def env_disabled_extensions() -> set[str]:
    """The ids ``RAGBITS_DISABLE_EXTENSIONS`` turns off, read on every resolution."""
    return {ext.strip() for ext in os.getenv("RAGBITS_DISABLE_EXTENSIONS", "").split(",") if ext.strip()}


def resolve_extensions(
    *, overrides: Mapping[str, Extension] | None = None, disabled: Iterable[str] = (), discover: bool = True
) -> dict[str, Extension]:
    """Resolve installed factories, explicit replacements and both disable switches.

    With ``discover=False`` no ``rb2.extensions`` factory is loaded or called: the set is exactly
    the declared ``overrides`` (extensions, channels and themes) less both disable switches.
    Individual extensions still decide which capabilities their configuration enables.
    """
    resolved = discover_extensions() if discover else {}
    resolved.update(overrides or {})
    for ext_id in set(disabled) | env_disabled_extensions():
        resolved.pop(ext_id, None)
    return normalize_extensions(resolved)


@dataclass(frozen=True)
class ApplicationConfig:
    """The resolved values shared by build and lifespan; never rediscovered at startup.

    Extension objects retain their identity for compatibility with register/use helpers. The
    registries themselves are fresh copies, so later registration cannot alter a built app.
    Feature payloads and agent-space rosters are snapshotted by the runtime at the same build.
    """

    extensions: dict[str, Extension]
    schemas: dict[str, Schema]
    schema_owners: dict[str, str]
    identity_providers: tuple[IdentityProvider, ...]
    user_directory: Callable[[Database], UserDirectory] | None
    linked_identities: Callable[[Database], LinkedIdentities] | None
    no_auth: bool
    adapters: dict[str, AgentAdapter]
    erase_usage: str
    classify_inline: bool

    @classmethod
    def resolve(
        cls,
        *,
        application: RagbitsApp | None,
        extensions: dict[str, Extension] | None,
        adapters: dict[str, AgentAdapter] | None,
        erase_usage: str,
        classify_inline: bool,
    ) -> ApplicationConfig:
        effective = resolve_adapters(adapters or {})
        validate_adapter_names(effective)
        if extensions is not None:
            resolved = normalize_extensions(extensions)
        elif application is not None:
            resolved = application._resolve_extensions()
        else:
            resolved = resolve_extensions()
        if application is not None:
            for extension in resolved.values():
                if extension.configure is not None:
                    extension.configure(application)
        # Inspection can check declared names without importing or instantiating any SDK.
        names = set(effective)
        if adapters is None and application is not None:
            names.update(application.agents())
        validate_reserved_names(names, (sdk for ext in resolved.values() for sdk in ext.reserved_sdks))
        # A surface names a channel, installed whether or not this app added it.
        warn_unknown_surfaces(resolved, installed_channel_ids())
        identity = resolve_identity(resolved)
        providers = list(identity.providers if identity is not None else ())
        no_auth = no_auth_enabled()
        if no_auth:
            providers.append(NoAuthProvider())
        elif not providers:
            providers.append(LauncherIdentityProvider())
        return cls(
            extensions=resolved,
            schemas=installed_schemas(resolved),
            schema_owners=schema_owners(resolved),
            identity_providers=tuple(providers),
            user_directory=identity.directory if identity is not None else None,
            linked_identities=identity.linked_identities if identity is not None else None,
            no_auth=no_auth,
            adapters=effective,
            erase_usage=erase_usage,
            classify_inline=classify_inline,
        )

    def build_runtime(self, application: RagbitsApp | None, **options: Any) -> AgentRuntime:
        """Validate flags, policy slots, rosters and public payloads without opening the database."""
        return AgentRuntime(
            extensions=self.extensions,
            identity=IdentityContribution(self.identity_providers, self.user_directory, self.linked_identities),
            erase_usage=self.erase_usage,
            feature_flags=application.feature_flags() if application is not None else None,
            **options,
        )
