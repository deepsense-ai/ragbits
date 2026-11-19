"""The MCP server one channel runs: the SDK's low-level server over streamable HTTP, stateless.

Stateless on purpose. Every request is authenticated on its own (a bearer, resolved by the identity
seam), so a session would bind nothing the credential does not, and a stateless server needs no
affinity: any instance answers any request, and a restart loses no client.

The caller reaches the handlers through the ASGI scope — the endpoint resolves them before the SDK
sees the request, and the transport hands the handler that request back as its
``request_context.request`` — never through a context variable, which the SDK's task group would not
carry.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Iterable
from typing import Any

from pydantic import AnyUrl
from rb2.ext import Principal

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings

from .catalog import Catalog, ToolRefused, failure_text, output_schema, result_parts

logger = logging.getLogger(__name__)

#: Where the endpoint leaves the caller and what they hold, on the request's ASGI scope.
PRINCIPAL_KEY = "rb2.mcp.principal"
HELD_KEY = "rb2.mcp.held_scopes"


def build_server(catalog: Catalog, *, name: str, version: str, instructions: str | None) -> Server:
    server: Server = Server(name, version=version, instructions=instructions)

    def caller() -> tuple[Principal, frozenset[str]]:
        request = server.request_context.request
        scope: dict[str, Any] = getattr(request, "scope", None) or {}
        principal = scope.get(PRINCIPAL_KEY)
        if not isinstance(principal, Principal):
            # The endpoint resolves every request before the SDK sees it; reaching here without one
            # means something else mounted the session manager.
            raise PermissionError("unauthenticated MCP request")
        return principal, scope.get(HELD_KEY) or frozenset()

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        _, held = caller()
        listed = []
        for declaration in catalog.visible_tools(held):
            annotations = declaration.annotations
            schema, _ = output_schema(declaration)
            listed.append(
                types.Tool(
                    name=declaration.name,
                    title=annotations.title,
                    description=declaration.description,
                    inputSchema=declaration.parameters,
                    outputSchema=schema,
                    annotations=types.ToolAnnotations(
                        title=annotations.title,
                        readOnlyHint=annotations.read_only,
                        destructiveHint=annotations.destructive,
                        idempotentHint=annotations.idempotent,
                        openWorldHint=annotations.open_world,
                    ),
                )
            )
        return listed

    # The SDK's own input check reads a tool cache shared by every caller; the declaration's input
    # model checks the arguments instead, for this caller's own tool.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        principal, held = caller()
        try:
            value = await catalog.call(name, arguments, principal, held)
        except ToolRefused as refused:
            return _error(str(refused))
        except Exception as exc:
            logger.warning("MCP tool %s failed for %s", name, principal.user_id, exc_info=exc)
            return _error(failure_text(name, exc))
        declaration = catalog.tools[name].declaration
        schema, wrapped = output_schema(declaration)
        text, structured = result_parts(value, wrapped=wrapped, structured=schema is not None)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)], structuredContent=structured, isError=False
        )

    @server.list_resources()
    async def list_resources() -> list[types.Resource]:
        _, held = caller()
        return [
            types.Resource(
                uri=AnyUrl(resource.uri),
                name=resource.name,
                title=resource.title,
                description=resource.description,
                mimeType=resource.mime_type,
            )
            for resource in catalog.visible_resources(held)
        ]

    @server.read_resource()
    async def read_resource(uri: AnyUrl) -> Iterable[ReadResourceContents]:
        principal, held = caller()
        resource = catalog.resource(str(uri), held)
        if resource is None:
            raise ValueError(f"No resource {str(uri)!r} is available to you.")
        content = await resource.content(principal)
        mime = resource.mime_type or ("text/plain" if isinstance(content, str) else "application/octet-stream")
        return [ReadResourceContents(content=content, mime_type=mime)]

    return server


def _error(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=True)


class SessionManagers:
    """The SDK's session manager, one per server lifetime (it runs once), entered in the channel's
    lifespan so it is running before the first request."""

    def __init__(self, server: Server) -> None:
        self._server = server
        self.current: StreamableHTTPSessionManager | None = None

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[StreamableHTTPSessionManager]:
        manager = StreamableHTTPSessionManager(
            self._server,
            stateless=True,
            # The Host check guards an unauthenticated localhost server against DNS rebinding; every
            # request here carries a credential the identity seam checks, and the public host is the
            # launcher's, which this server cannot know.
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        async with manager.run():
            self.current = manager
            try:
                yield manager
            finally:
                self.current = None
