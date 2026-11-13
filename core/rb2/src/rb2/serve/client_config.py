"""Public client configuration, independent of presentation and channels."""

from typing import Any

from fastapi import APIRouter, FastAPI, Request

from rb2.core.runtime import AgentRuntime

from .identity import sign_in_description


async def client_config(app: FastAPI, runtime: AgentRuntime) -> dict[str, Any]:
    """Only public sign-in metadata and extension public configuration belong here.

    Extension config is a public, static contract, never an administrative or user payload.
    Both client endpoints apply runtime feature flags through this function.
    """
    return {
        "authentication": sign_in_description(app),
        "features": await runtime.current_feature_config(),
    }


def client_config_router(runtime: AgentRuntime) -> APIRouter:
    router = APIRouter()

    @router.get("/api/client-config")
    async def read_config(request: Request) -> dict[str, Any]:
        return await client_config(request.app, runtime)

    return router
