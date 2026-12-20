"""OpenAPI response descriptions for core's conversation, blob, health and web-config routes.

The models here *document* what the routes already return; the routes do not validate or
re-serialize through them. Each route keeps ``response_model=None`` and names its model under
``responses={200: {"model": ...}}``, so FastAPI publishes the schema while the handler's dict goes
out exactly as built. That matters because extensions add fields on the way out
(``ConversationReads.augment_conversation_list`` / ``augment_conversation`` — sharing, feedback
ratings, generated files, conversation sections) and a validating model would either drop them or
turn an unexpected value into a 500. Every model therefore allows extra properties, and the
schema says so (``additionalProperties: true``).

The ``*_RESPONSES`` mappings add the refusals each route is expected to give, with the
``{"detail": ...}`` body ``HTTPException`` produces.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Open(BaseModel):
    """A documented payload that extensions may extend with further keys."""

    model_config = ConfigDict(extra="allow")


class ErrorResponse(BaseModel):
    """The body of an HTTP refusal."""

    detail: str = Field(description="A readable reason. Branch on the status code, never on this text.")


# --- conversations -------------------------------------------------------------------------------


class ConversationSummary(_Open):
    """One row of the conversation list. Rows the caller owns and rows a sharing extension adds
    share this shape; the sharing extension may add further keys (``shared_with``, ``org_link``)."""

    conversation_id: str
    title: str | None
    sdk: str | None = Field(description="The adapter the conversation is pinned to.")
    channel: str | None = Field(description="The channel the conversation started in, when recorded.")
    status: str | None
    parent_conversation_id: str | None = Field(
        description="The conversation this one was started from. It may name one erased since or not listed."
    )
    created_at: str = Field(json_schema_extra={"format": "date-time"})
    updated_at: str = Field(json_schema_extra={"format": "date-time"})
    owned: bool
    shared_by: str | None = Field(description="Who shared it with the caller; null for an owned row.")
    permission: Literal["read", "write"] = Field(
        description="`write` lets the caller post a turn; `read` is transcript only."
    )
    unseen: bool = Field(description="Shared with the caller and not opened yet.")


class ConversationSection(_Open):
    """A group of conversations an extension lists apart from the main list. The contributing
    extension adds its own presentation keys (actions, placement, collapsing)."""

    id: str
    title: str
    conversations: list[ConversationSummary]


class ConversationList(_Open):
    """``GET /api/conversations``: owned rows first, then any rows extensions append."""

    conversations: list[ConversationSummary]
    sections: list[ConversationSection] = Field(
        default_factory=list, description="Present only when an extension contributes a section."
    )


class ReplayTurn(_Open):
    """One turn of a replay: the user's input and the stored AG-UI events, in stream order."""

    turn_index: int
    user: Any = Field(description="The turn's user message, or null when the log holds none.")
    events: list[dict[str, Any]] = Field(description="AG-UI events exactly as they went over the wire.")


class ConversationReplay(_Open):
    """``GET /api/conversations/replay``. Extensions may add keys: ``feedback`` and
    ``conversation_rating`` (ratings, the owner's only), ``files`` (generated files)."""

    conversation_id: str
    title: str | None
    sdk: str | None
    channel: str | None
    status: str | None
    owned: bool
    permission: Literal["read", "write"]
    turns: list[ReplayTurn]


class ConversationActivity(_Open):
    """``GET /api/conversations/activity``: when the conversation last changed."""

    conversation_id: str
    updated_at: str = Field(json_schema_extra={"format": "date-time"})


class UsageCall(_Open):
    """One billed model call."""

    call_index: int
    agent_id: str | None
    provider: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cached_tokens: int | None
    cache_write_tokens: int | None
    cost_usd: float | None
    at: str | None = Field(json_schema_extra={"format": "date-time"})
    duration_ms: float | None
    purpose: str | None = Field(description="Why the call was made, e.g. `compaction`; null for the reply itself.")


class UsageTurn(_Open):
    """The billed model calls of one turn."""

    turn_index: int
    prompt: str | None = Field(description="The start of the turn's user message.")
    calls: list[UsageCall]


class ConversationUsage(_Open):
    """``GET /api/conversations/usage``: per-turn model usage, the owner's only."""

    conversation_id: str
    turns: list[UsageTurn]


# --- liveness ------------------------------------------------------------------------------------


class Health(_Open):
    """``GET /health``: liveness, and which instance of which build answered."""

    status: Literal["ok"]
    instance: str | None = Field(description="The launcher-assigned instance; null when no launcher started it.")
    ragbits_version: str | None = Field(description="The installed `rb2` version; null from an uninstalled tree.")


# --- web channel configuration -------------------------------------------------------------------


class WebWelcome(_Open):
    title: str | None
    message: str | None


class WebThemes(_Open):
    available: list[str]
    default: str
    custom: dict[str, dict[str, Any]] = Field(
        description="Added themes by id: label, extends, dark and a stylesheet path relative to the API root."
    )


class WebUi(_Open):
    """The web channel's presentation settings."""

    title: str
    logo_url: str | None
    welcome: WebWelcome
    conversation_starters: list[Any]
    themes: WebThemes
    supports_upload: bool
    upload_limits: dict[str, Any] | None = Field(default=None, description="Present only when uploads are on.")
    console_url: str | None = Field(default=None, description="Present only when the application names one.")
    plugins: list[str] = Field(description="Ids of the enabled extensions that ship a web surface.")
    modules: dict[str, dict[str, Any]] | None = Field(
        default=None, description="Runtime web modules by extension id; present only when any are served."
    )


class WebConnections(_Open):
    available: list[Any] = Field(description="The connection catalog, without per-user state.")


class WebConfig(_Open):
    """``GET /api/config``: what the chat app boots on. Public, read before sign-in."""

    authentication: dict[str, Any] = Field(description="Public sign-in metadata.")
    features: dict[str, dict[str, Any]] = Field(
        description="Public configuration by extension id. `{\"enabled\": false}` marks a switched-off feature; "
        "an absent key, an absent feature."
    )
    customization: Any = None
    user_settings: dict[str, Any]
    supports_upload: bool
    debug_mode: bool
    conversation_history: bool
    show_usage: bool
    connections: WebConnections
    ui: WebUi


# --- responses per route -------------------------------------------------------------------------

_UNAUTHENTICATED: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Not authenticated"},
    403: {"model": ErrorResponse, "description": "Access refused for this account"},
    503: {"model": ErrorResponse, "description": "Access could not be verified; retry"},
}
_UNKNOWN_CONVERSATION = {404: {"model": ErrorResponse, "description": "Unknown or unreadable conversation"}}

CONVERSATION_LIST_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"model": ConversationList, "description": "The caller's conversations, latest first"},
    **_UNAUTHENTICATED,
}
CONVERSATION_REPLAY_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"model": ConversationReplay, "description": "Turn-grouped replay"},
    **_UNAUTHENTICATED,
    **_UNKNOWN_CONVERSATION,
}
CONVERSATION_ACTIVITY_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"model": ConversationActivity, "description": "When the conversation last changed"},
    **_UNAUTHENTICATED,
    **_UNKNOWN_CONVERSATION,
}
CONVERSATION_USAGE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"model": ConversationUsage, "description": "Per-turn model usage"},
    **_UNAUTHENTICATED,
    404: {"model": ErrorResponse, "description": "Unknown conversation, or not the caller's own"},
}
BLOB_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "The blob's bytes, as a download, with the media type it was stored with",
        "content": {"*/*": {"schema": {"type": "string", "format": "binary"}}},
        "headers": {
            "Content-Disposition": {"description": "Always `attachment`", "schema": {"type": "string"}},
            "X-Content-Type-Options": {"description": "Always `nosniff`", "schema": {"type": "string"}},
        },
    },
    **_UNAUTHENTICATED,
    404: {"model": ErrorResponse, "description": "Unknown blob, or one the caller may not read"},
}
HEALTH_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"model": Health, "description": "This instance is live"},
}
WEB_CONFIG_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"model": WebConfig, "description": "The web channel's boot configuration"},
}

__all__ = [
    "BLOB_RESPONSES",
    "CONVERSATION_ACTIVITY_RESPONSES",
    "CONVERSATION_LIST_RESPONSES",
    "CONVERSATION_REPLAY_RESPONSES",
    "CONVERSATION_USAGE_RESPONSES",
    "HEALTH_RESPONSES",
    "WEB_CONFIG_RESPONSES",
    "ConversationActivity",
    "ConversationList",
    "ConversationReplay",
    "ConversationSection",
    "ConversationSummary",
    "ConversationUsage",
    "ErrorResponse",
    "Health",
    "ReplayTurn",
    "UsageCall",
    "UsageTurn",
    "WebConfig",
    "WebUi",
]
