"""The MCP channel: an application's tools and resources, served as an MCP server (ADR 0265).

    from rb2.mcp import McpResource, mcp

    async def search_flights(origin: str, destination: str) -> list[Flight]:
        \"\"\"Find flights between two airports.\"\"\"

    async def my_bookings(principal: Principal) -> list[Booking]:   # the caller, never an argument
        \"\"\"The caller's own bookings.\"\"\"

    app.add_channel(
        mcp(
            tools=[search_flights, my_bookings],
            resources=[McpResource("travel://policy", "Travel policy", read=POLICY, mime_type="text/markdown")],
        )
    )

One streamable-HTTP endpoint (``/mcp`` unless ``path`` says otherwise). Every request carries a bearer
the identity seam resolves — the channel vouches for nobody (ADR 0034):

- **a person**, through an OAuth client (Claude, an IDE): the client discovers this endpoint's
  protected-resource metadata (RFC 9728), which names the project as its authorization server when the
  application serves one (``auth(authorization_server=True)``, ADR 0267), and the person consents there;
- **a service account**, through a key an operator minted for it on the console's Channels page
  (ADR 0266) and the client sends as ``Authorization: Bearer ragbits_sk_…``.

Either way the caller is the account's current record: its roles and scopes decide which tools it sees
(a tool annotated with a ``scope`` is hidden from a caller without it), and an operator disabling it
stops it on the next request. ``scope`` on the channel itself is one every caller must hold.

No turn runs here: the channel exposes the application's tools, not its agents.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import logging
import re
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from dataclasses import asdict
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from rb2.ext import Extension, Server, ServerContext
from rb2.ext.channel import (
    AgentRuntime,
    Channel,
    ChannelAction,
    ChannelActionRefused,
    ChannelDescription,
    ChannelEndpoint,
    ChannelFact,
    ChannelKey,
)
from rb2.ext.config import base_url, default_tenant
from rb2.ext.http import get_principal
from rb2.ext.identity import LinkRefused, ServiceAccountKey, held_scopes
from rb2.ext.tools import ToolDeclaration
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from .catalog import Binder, Catalog, McpResource, ToolRefused
from .server import HELD_KEY, PRINCIPAL_KEY, SessionManagers, build_server

logger = logging.getLogger(__name__)

EXTENSION_ID = "mcp"
DEFAULT_PATH = "/mcp"
#: RFC 9728's well-known prefix; the resource's path is appended to it.
PROTECTED_RESOURCE_METADATA = "/.well-known/oauth-protected-resource"
#: The ``origin_source`` of a service account a minted key creates (ADR 0223).
KEY_ORIGIN = "mcp-key"
#: What a service account's name may be, from the console.
_ACCOUNT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")

__all__ = ["DEFAULT_PATH", "EXTENSION_ID", "Binder", "McpChannel", "McpResource", "ToolRefused", "mcp"]


def _version() -> str:
    try:
        return importlib.metadata.version("rb2-mcp")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover - a source checkout
        return "0"


class McpChannel:
    """One MCP channel, as :func:`mcp` configures it."""

    def __init__(  # noqa: PLR0913 — the factory's keywords, kept
        self,
        catalog: Catalog,
        *,
        path: str,
        name: str,
        instructions: str | None,
        scope: str | None,
        tenant: str | None,
        service_account_role: str | None,
    ) -> None:
        self.catalog = catalog
        self.path = path
        self.name = name
        self.scope = scope
        self.tenant = tenant
        self.service_account_role = service_account_role
        self.managers = SessionManagers(build_server(catalog, name=name, version=_version(), instructions=instructions))

    # --- where it answers ---------------------------------------------------------------------------

    @property
    def resource(self) -> str:
        """This endpoint's canonical URL — what a token or a key is issued for (RFC 8707)."""
        return f"{base_url().rstrip('/')}{self.path}"

    @property
    def metadata_path(self) -> str:
        return f"{PROTECTED_RESOURCE_METADATA}{self.path}"

    def tenant_key(self) -> str:
        return self.tenant or default_tenant()

    # --- the extension ------------------------------------------------------------------------------

    def extension(self) -> Extension:
        return Extension(
            EXTENSION_ID,
            server=Server(lifespan=self.lifespan),
            channel=Channel(mount=self.mount, describe=self.describe, administer=self.administer),
        )

    @contextlib.asynccontextmanager
    async def lifespan(self, ctx: ServerContext) -> AsyncIterator[None]:
        async with self.managers.running():
            yield None

    def mount(self, runtime: AgentRuntime, app: FastAPI) -> None:
        endpoint = _Endpoint(self)
        app.router.routes.append(Route(self.path, endpoint=endpoint, methods=["GET", "POST", "DELETE"]))
        app.add_api_route(self.metadata_path, self.protected_resource, methods=["GET"], include_in_schema=False)
        if self.path != "/":
            # Clients that do not read the challenge look at the root first (RFC 9728 §3.1, and MCP's
            # fallback): served here too unless something else already answers it.
            served = {getattr(route, "path", None) for route in app.router.routes}
            if PROTECTED_RESOURCE_METADATA not in served:
                app.add_api_route(
                    PROTECTED_RESOURCE_METADATA, self.protected_resource, methods=["GET"], include_in_schema=False
                )

    async def protected_resource(self, request: Request) -> JSONResponse:
        """RFC 9728 metadata: this endpoint, and who issues tokens for it — the project itself, when its
        identity extension serves an authorization server."""
        document: dict[str, Any] = {
            "resource": self.resource,
            "bearer_methods_supported": ["header"],
            "resource_name": self.name,
        }
        runtime = getattr(request.app.state, "runtime", None)
        if runtime is not None and _authorization_server_configured(runtime):
            document["authorization_servers"] = [base_url().rstrip("/")]
        return JSONResponse(document, headers={"Cache-Control": "no-store"})

    # --- the console ----------------------------------------------------------------------------------

    async def describe(self, runtime: AgentRuntime) -> ChannelDescription:
        keys_store = runtime.service_account_keys()
        keys: list[ServiceAccountKey] = (
            list(await keys_store.keys(self.tenant_key(), self.resource)) if keys_store else []
        )
        oauth = _authorization_server_configured(runtime)
        problems = []
        if not oauth and keys_store is None:
            problems.append(
                "Nobody can connect: the identity extension issues neither OAuth tokens nor service account "
                "keys. Add auth(authorization_server=True) for people."
            )
        accounts = [account.name for account in await runtime.service_accounts(self.tenant_key())]
        return ChannelDescription(
            title="MCP",
            summary=(
                "The application's tools and resources as an MCP server: people connect through an OAuth client, "
                "service accounts with a key minted here."
            ),
            facts=(
                ChannelFact("Tools", ", ".join(self.catalog.tools) or None),
                ChannelFact("Resources", ", ".join(r.name for r in self.catalog.resources.values()) or None),
                ChannelFact(
                    "People sign in",
                    "with OAuth, on this project's consent page" if oauth else None,
                    help=None if oauth else "Serve auth(authorization_server=True) to let people connect a client.",
                ),
                ChannelFact("Every caller needs scope", self.scope),
                ChannelFact("Service account keys", "minted here" if keys_store else None),
            ),
            endpoints=(
                ChannelEndpoint(
                    "MCP endpoint",
                    self.resource,
                    help="Give this URL to the MCP client (streamable HTTP).",
                ),
            ),
            problems=tuple(problems),
            actions=("mint_key", "revoke_key") if keys_store else (),
            options={"service_accounts": accounts},
            keys=tuple(_channel_key(key) for key in keys),
        )

    async def administer(self, runtime: AgentRuntime, action: ChannelAction) -> Mapping[str, Any]:
        if action.name == "mint_key":
            return await self._mint(runtime, action)
        if action.name == "revoke_key":
            return await self._revoke(runtime, action)
        raise ChannelActionRefused(f"The MCP channel has no action {action.name!r}.")

    async def _mint(self, runtime: AgentRuntime, action: ChannelAction) -> Mapping[str, Any]:
        account = action.arguments.get("service_account")
        label = action.arguments.get("label")
        if not isinstance(account, str) or not _ACCOUNT_NAME.match(account.strip()):
            raise ChannelActionRefused("Name the service account: letters, digits, spaces, '.', '_' or '-'.")
        if not isinstance(label, str) or not label.strip():
            raise ChannelActionRefused("Give the key a label, so it can be told apart and revoked.")
        try:
            key, secret = await runtime.mint_service_account_key(
                tenant_key=self.tenant_key(),
                service_account=account.strip(),
                label=label,
                resource=self.resource,
                by=action.by,
                roles=[self.service_account_role] if self.service_account_role else [],
                origin_source=KEY_ORIGIN,
            )
        except LinkRefused as refused:
            raise ChannelActionRefused(str(refused)) from refused
        return {"key": asdict(_channel_key(key)), "secret": secret}

    async def _revoke(self, runtime: AgentRuntime, action: ChannelAction) -> Mapping[str, Any]:
        key_id = action.arguments.get("key")
        store = runtime.service_account_keys()
        if store is None:
            raise ChannelActionRefused("No identity extension on this server keeps service account keys.")
        if not isinstance(key_id, str) or not key_id:
            raise ChannelActionRefused("Name the key to revoke.")
        revoked = await store.revoke_key(tenant_key=self.tenant_key(), key_id=key_id, by=action.by)
        if revoked is None or revoked.resource != self.resource:
            raise ChannelActionRefused("There is no such key on this channel.")
        return {"revoked": revoked.id}


class _Endpoint:
    """The MCP endpoint: resolve the caller, then hand the request to the SDK's transport.

    A request without a credential, or with one the identity seam refuses, is answered here with the
    challenge RFC 9728 and the MCP authorization profile describe — ``WWW-Authenticate: Bearer`` naming
    this endpoint's metadata — so a client can find out where to get a token."""

    def __init__(self, channel: McpChannel) -> None:
        self.channel = channel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        try:
            principal = await get_principal(request)
        except HTTPException as exc:
            await self._challenge(request, exc.status_code, str(exc.detail))(scope, receive, send)
            return
        held = await held_scopes(request.app, principal) or frozenset()
        if self.channel.scope is not None and self.channel.scope not in held:
            await self._challenge(request, 403, f"This endpoint needs the {self.channel.scope!r} scope.")(
                scope, receive, send
            )
            return
        manager = self.channel.managers.current
        if manager is None:
            await JSONResponse({"error": "the MCP channel is not running"}, status_code=503)(scope, receive, send)
            return
        scope[PRINCIPAL_KEY] = principal
        scope[HELD_KEY] = held
        await manager.handle_request(scope, receive, send)

    def _challenge(self, request: Request, status_code: int, detail: str) -> JSONResponse:
        metadata = f"{base_url().rstrip('/')}{self.channel.metadata_path}"
        parameters = [f'resource_metadata="{metadata}"']
        if status_code == 401 and request.headers.get("authorization"):
            parameters.insert(0, 'error="invalid_token"')
        elif status_code == 403:
            parameters.insert(0, 'error="insufficient_scope"')
        if self.channel.scope is not None:
            parameters.append(f'scope="{self.channel.scope}"')
        return JSONResponse(
            {"error": "unauthorized" if status_code == 401 else "forbidden", "error_description": detail},
            status_code=status_code,
            headers={"WWW-Authenticate": f"Bearer {', '.join(parameters)}", "Cache-Control": "no-store"},
        )


def _channel_key(key: ServiceAccountKey) -> ChannelKey:
    return ChannelKey(
        id=key.id,
        label=key.label,
        service_account=key.service_account,
        prefix=key.prefix,
        resource=key.resource,
        created_at=key.created_at,
        created_by=key.created_by,
        last_used_at=key.last_used_at,
    )


def _authorization_server_configured(runtime: AgentRuntime) -> bool:
    """Whether the identity extension says it serves an authorization server — read off what it
    publishes as its feature config, so the channel names no identity distribution."""
    for extension in runtime.extensions.values():
        server = getattr(extension, "server", None)
        config = getattr(server, "config", None)
        if extension.policy is None or getattr(extension.policy, "identity", None) is None or config is None:
            continue
        try:
            published = config()
        except Exception:  # a config that raises is the extension's problem, not this page's
            continue
        if isinstance(published, Mapping) and published.get("authorization_server"):
            return True
    return False


def mcp(  # noqa: PLR0913 — one keyword per setting
    *,
    tools: Iterable[ToolDeclaration | Callable[..., Any]] = (),
    resources: Iterable[McpResource] = (),
    bind: Binder | None = None,
    path: str = DEFAULT_PATH,
    name: str = "ragbits",
    instructions: str | None = None,
    scope: str | None = None,
    tenant: str | None = None,
    service_account_role: str | None = None,
) -> Extension:
    """The MCP channel, for ``app.add_channel(...)`` (ADR 0265).

    ``tools`` are functions — declared by their own name and docstring, a parameter typed
    :class:`~rb2.ext.Principal` filled with the caller — or :func:`rb2.declare_tool` declarations,
    which ``bind(declaration, principal)`` runs: it answers the handler for that caller, or ``None`` to
    refuse. ``resources`` are :class:`McpResource`. A tool or resource naming a ``scope`` is hidden from
    a caller who does not hold it; ``scope`` here is one every caller must hold.

    ``path`` is the endpoint; ``name`` and ``instructions`` are what the server tells a client about
    itself. ``tenant`` is the one service account keys are minted in (the default tenant otherwise), and
    ``service_account_role`` the role a service account a minted key creates starts with.
    """
    if not path.startswith("/") or path != path.rstrip("/") or "{" in path:
        raise ValueError(f"mcp(): path must be a literal absolute path without a trailing slash, got {path!r}")
    catalog = Catalog.build(tools, resources, bind)
    return McpChannel(
        catalog,
        path=path,
        name=name,
        instructions=instructions,
        scope=scope,
        tenant=tenant,
        service_account_role=service_account_role,
    ).extension()
