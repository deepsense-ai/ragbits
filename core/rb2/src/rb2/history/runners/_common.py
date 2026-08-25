"""Shared runner bits: the demo tool, system prompts, and a small uniform turn result."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from importlib import metadata


def sdk_version(*dist_names: str) -> str | None:
    """Installed version of the first matching distribution (stamped onto every message row).

    The native payloads are only replayable with the parser that matches the SDK version that wrote
    them, so each row records which version that was. Multiple names cover renamed dists
    (``pydantic-ai`` installs as ``pydantic-ai-slim``).
    """
    for name in dist_names:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return None


def error_summary(exc: BaseException, limit: int = 2000) -> str:
    """One-line exception summary for the usage row of a failed turn."""
    return f"{type(exc).__name__}: {exc}"[:limit]


# System prompt for the SDKs that expose the weather tool (OpenAI Agents, Pydantic AI).
SYSTEM_PROMPT = (
    "You are a concise assistant. Answer briefly in English. When asked about the weather, use the get_weather tool."
)
# Claude Agent SDK turns run tool-less in this PoC (custom tools there need an MCP server), so it gets a
# prompt that does not promise a tool.
CLAUDE_SYSTEM_PROMPT = "You are a concise assistant. Answer briefly in English."

WEATHER = {"Warsaw": "18°C, sunny", "Krakow": "16°C, cloudy", "Gdansk": "14°C, windy"}


def get_weather(city: str) -> str:
    """Return the current weather for a city."""
    return WEATHER.get(city, "20°C, partly cloudy")


@dataclass
class TurnResult:
    """Uniform result of a single conversation turn, whatever the SDK."""

    sdk: str
    conversation_id: str
    turn_index: int
    output: str
    input_tokens: int
    output_tokens: int


def to_data_uri(data: bytes, media_type: str) -> str:
    return f"data:{media_type};base64,{base64.b64encode(data).decode()}"


def parse_data_uri(uri: str) -> tuple[str, bytes]:
    """ "data:image/png;base64,XXXX" -> ("image/png", raw_bytes)."""
    header, b64 = uri.split(",", 1)
    media_type = header[len("data:") :].split(";", 1)[0]
    return media_type, base64.b64decode(b64)
