"""Claude Agent SDK adapter: ``query()`` + the hand-written AG-UI mapper + durable sessions.

Continuation is the SDK's native mechanism — resume by session id — but made durable: the session
transcript is mirrored to the server's embedded database via ``options.session_store`` (``serve/session_store.py``),
so ``resume`` works across processes and machines, not just against local CLI files. The
conversation's ``memory``/``new_memory`` blob is unused here; the session store *is* the agent-native
memory for this SDK.

Lifecycle events (RUN_STARTED/RUN_FINISHED) are emitted here because, unlike Pydantic AI's adapter,
the mapper only covers message content. The SDK never echoes the user prompt back, so the app-side
event log gets the user message from the run input, not from this stream.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import BaseEvent, RunAgentInput, RunFinishedEvent, RunStartedEvent
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

# Shared with the history runner on purpose: per-(turn, model) usage normalisation must not fork.
from rb2.history.runners._common import CLAUDE_SYSTEM_PROMPT
from rb2.serve.agents.base import TurnContext
from rb2.serve.artifacts import (
    ArtifactSink,
    attachment_parts,
    drain_artifacts,
    reset_artifact_sink,
    set_artifact_sink,
)
from rb2.serve.events import last_user_message, usage_by_model_from_calls, usage_event
from rb2.serve.registration import user_context_from

from .connected_tools import SERVER_NAME, build_connection_tools
from .mapper import ClaudeAguiMapper
from .runner import _llm_calls, _usage_dict

logger = logging.getLogger("serve")


def _b64(source: Any) -> str:
    """Raw base64 for an ``InputContentDataSource`` (strip a ``data:...;base64,`` prefix if present)."""
    value = source.value
    if value.startswith("data:") and ";base64," in value:
        return value.split(";base64,", 1)[1]
    return value


def _content_blocks(run_input: RunAgentInput, text: str) -> str | list[dict[str, Any]]:
    """Anthropic content blocks for the trailing user message, or plain ``text`` if no uploads.

    Uploaded images/documents become native Anthropic ``image``/``document`` blocks so Claude reads
    them directly; audio/video are dropped (unsupported) with a warning. The leading ``text`` block
    is omitted when ``text`` is empty (upload-only turns are allowed and Anthropic rejects an empty
    text block). Uploads ride the trailing user message (@nb/adr/0005)."""
    parts = attachment_parts(run_input)
    if not parts:
        return text
    blocks: list[dict[str, Any]] = [{"type": "text", "text": text}] if text.strip() else []
    for part in parts:
        source = part.source
        if part.type == "image":
            blocks.append({"type": "image", "source": _anthropic_source(source)})
        elif part.type == "document":
            blocks.append({"type": "document", "source": _anthropic_source(source, allow_text=True)})
        else:
            logger.warning("dropping unsupported Claude input part of type %r", part.type)
    return blocks


def _anthropic_source(source: Any, allow_text: bool = False) -> dict[str, Any]:
    """AG-UI ``InputContentSource`` → an Anthropic block ``source`` (url / base64 / text)."""
    mime = source.mime_type or "application/octet-stream"
    if source.type == "url":
        return {"type": "url", "url": source.value}
    if allow_text and mime.startswith("text/"):
        text = base64.b64decode(_b64(source)).decode("utf-8", "replace")
        return {"type": "text", "media_type": "text/plain", "data": text}
    return {"type": "base64", "media_type": mime, "data": _b64(source)}


async def _stream_prompt(content: list[dict[str, Any]]) -> AsyncIterable[dict[str, Any]]:
    """One-shot streaming-input envelope carrying a multimodal user message."""
    yield {"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None}


@dataclass
class ClaudeAgentAdapter:
    model: str
    system_prompt: str = CLAUDE_SYSTEM_PROMPT
    allowed_tools: list[str] = field(default_factory=list)
    max_turns: int = 8
    permission_mode: str = "bypassPermissions"
    # The app's connection catalog (``rb2.connections.connections()`` — the same object passed to
    # ``app.use``): the class adapter has no agent-function seam to build connection tools in, so it
    # resolves them itself in _stream, per turn, from this explicitly-passed catalog.
    connections: Any | None = None

    sdk = "claude_agent"
    # Tells the app to hand this adapter a database-backed SessionStore per run.
    needs_session_store = True

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        user = last_user_message(run_input)
        # Uploaded files ride the trailing user message as native Anthropic content blocks
        # (@nb/adr/0004); a multimodal message goes through the SDK's streaming-input envelope.
        content = _content_blocks(run_input, user[1]) if user else ""
        prompt: str | AsyncIterable[dict[str, Any]] = content if isinstance(content, str) else _stream_prompt(content)

        options_kwargs: dict = dict(
            model=self.model,
            system_prompt=self.system_prompt,
            allowed_tools=list(self.allowed_tools),
            max_turns=self.max_turns,
            permission_mode=self.permission_mode,
            include_partial_messages=True,  # token-level TEXT_MESSAGE/REASONING deltas
            # A served agent must not inherit the host machine's Claude settings (user/project
            # CLAUDE.md leaked into replies without this).
            setting_sources=[],
        )
        if ctx.session_store is not None:
            options_kwargs["session_store"] = ctx.session_store
        if ctx.session_id:
            options_kwargs["resume"] = ctx.session_id

        # Connection-gated tools: Claude's only Python-tool mechanism is an in-process MCP server, so
        # (unlike Pydantic/OpenAI, whose agent function attaches tools itself) resolve + wrap them
        # here, per turn, closing over this turn's fresh credential. No catalog / nothing connected
        # => no server, and the turn runs exactly as before.
        if self.connections is not None:
            server, allowed = await build_connection_tools(self.connections, user_context_from(ctx))
            if server is not None:
                # Same constant the allow-list names are built from — see connected_tools.SERVER_NAME.
                options_kwargs["mcp_servers"] = {SERVER_NAME: server}
                # `allowed_tools` is an allowlist, and an *empty* one means "no allowlist" — the SDK
                # only passes --allowedTools when the list is non-empty. So it may only be extended
                # when it already exists: filling an empty list with just the connection tools would
                # turn "every tool is permitted" into "only these are", silently disabling the model's
                # built-in tools the moment a user connects something.
                if self.allowed_tools:
                    options_kwargs["allowed_tools"] = [*self.allowed_tools, *allowed]

        mapper = ClaudeAguiMapper()
        result: ResultMessage | None = None
        token = set_artifact_sink(ArtifactSink())
        try:
            async for message in query(prompt=prompt, options=ClaudeAgentOptions(**options_kwargs)):
                if isinstance(message, ResultMessage):
                    result = message
                for event in mapper.map(message):
                    yield event

            if result is None:
                # The SDK reports usage only in the ResultMessage, so a run that streamed content and
                # then died (CLI crash) records an `error` turn with ZERO tokens even though tokens
                # were consumed. Unavoidable here — the usage figures simply never arrived. Usage-row
                # semantics: a zero-token error turn is not a "free failure"; it may hide real spend.
                raise RuntimeError("Claude Agent SDK produced no ResultMessage for this run")

            ctx.new_session_id = result.session_id
            ctx.provider = "anthropic"
            ctx.model = mapper.last_model or self.model
            ctx.llm_calls = _llm_calls(result, ctx.model)
            usage = _usage_dict(result, result.session_id)
            usage["tool_calls"] = mapper.tool_calls
            ctx.usage = usage

            yield usage_event(usage_by_model_from_calls(ctx.llm_calls, total_cost_usd=result.total_cost_usd))
            # Files a tool produced via rb2.emit_artifact, just before RUN_FINISHED.
            async for event in drain_artifacts(ctx):
                yield event
        finally:
            reset_artifact_sink(token)
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
