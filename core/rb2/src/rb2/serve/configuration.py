"""Resolve one application's extension configuration before acquiring any resources.

The HTTP factory and RagbitsApp share this path. Explicit extension maps keep their historical
meaning (an exact set); discovery applies app overrides and disable switches. Stateful extension
objects are configured once per build, before identity, schemas, feature config or channels read
any of their parts.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rb2.db import Database, Schema

from rb2.core.adapter import AgentAdapter
from rb2.core.extension import (
    Extension,
    discover_extensions,
    installed_extension_ids,
    normalize_extensions,
    resolve_identity,
    warn_unknown_surfaces,
)
from rb2.core.identity import IdentityProvider, LinkedIdentities, UserDirectory
from rb2.core.schemas import installed_schemas, schema_owners

from .identity import NoAuthProvider, no_auth_enabled

if TYPE_CHECKING:
    from .application import RagbitsApp


def resolve_extensions(
    *, overrides: Mapping[str, Extension] | None = None, disabled: Iterable[str] = ()
) -> dict[str, Extension]:
    """Resolve installed factories, explicit replacements and both disable switches.

    Individual extensions still decide which capabilities their configuration enables.
    """
    resolved = discover_extensions()
    resolved.update(overrides or {})
    env_disabled = {ext.strip() for ext in os.getenv("RAGBITS_DISABLE_EXTENSIONS", "").split(",") if ext.strip()}
    for ext_id in set(disabled) | env_disabled:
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
    adapters: dict[str, AgentAdapter] | None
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
        if extensions is not None:
            resolved = normalize_extensions(extensions)
        elif application is not None:
            resolved = application._resolve_extensions()
        else:
            resolved = resolve_extensions()
        if application is not None:
            # A declaration names a feature the main file means to run (ADR 0104); one with no
            # installed, enabled extension behind it would be silently inert, which is the exact
            # failure explicit declaration exists to prevent.
            undeclared = sorted(set(application.declarations()) - set(resolved))
            if undeclared:
                listed = ", ".join(undeclared)
                raise ValueError(
                    f"the application declares feature(s) no enabled extension serves: {listed}. "
                    "Install the extension's distribution, or drop the disable() / RAGBITS_DISABLE_EXTENSIONS entry."
                )
            for extension in resolved.values():
                if extension.configure is not None:
                    extension.configure(application)
        from rb2.web.surface import WEB_CHANNEL_ID

        # The web channel ships in the wheel without an entry point (ADR 0168): a surface keyed
        # `web` names an installed channel even when this app did not add it.
        warn_unknown_surfaces(resolved, installed_extension_ids() | {WEB_CHANNEL_ID})
        identity = resolve_identity(resolved)
        providers = list(identity.providers if identity is not None else ())
        # With no identity extension installed nothing could ever authenticate a caller, so serve
        # without sign-in rather than 401 every request. RAGBITS_AUTH_DISABLED still forces it on
        # alongside installed providers.
        no_auth = no_auth_enabled() or not providers
        if no_auth:
            providers.append(NoAuthProvider())
        return cls(
            extensions=resolved,
            schemas=installed_schemas(resolved),
            schema_owners=schema_owners(resolved),
            identity_providers=tuple(providers),
            user_directory=identity.directory if identity is not None else None,
            linked_identities=identity.linked_identities if identity is not None else None,
            no_auth=no_auth,
            adapters=dict(adapters) if adapters is not None else None,
            erase_usage=erase_usage,
            classify_inline=classify_inline,
        )
