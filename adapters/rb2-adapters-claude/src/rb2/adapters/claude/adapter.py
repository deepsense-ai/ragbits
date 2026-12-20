"""Claude Agent SDK adapter: ``query()`` + the hand-written AG-UI mapper + durable sessions.

Continuation is the SDK's native mechanism — resume by session id — but made durable: the session
transcript is mirrored to the server's embedded database via ``options.session_store``
(``rb2/core/session_store.py``),
so ``resume`` works across processes and machines, not just against local CLI files. The
conversation's journalled memory is unused here; the session store *is* the agent-native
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
from rb2.adapter import (
    ArtifactSink,
    MemoryPolicy,
    SelfManaged,
    ToolSpec,
    TurnContext,
    attachment_parts,
    drain_artifacts,
    last_user_message,
    reset_artifact_sink,
    set_artifact_sink,
    usage_by_model_from_calls,
    usage_event,
)

# Shared with the history runner on purpose: per-(turn, model) usage normalisation must not fork.
from rb2.adapter.demo import CLAUDE_SYSTEM_PROMPT

from .connected_tools import SERVER_NAME, build_tools
from .mapper import ClaudeAguiMapper
from .runner import _check_result, _llm_calls, _usage_dict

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
    text block). Uploads ride the trailing user message."""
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


def _with_turn_context(ctx: TurnContext, text: str) -> str:
    """The user's text with this turn's ``turn``-placed context blocks ahead of it.

    Ahead, not behind: the blocks describe the message (a classification, today's date), so the
    model reads them before the thing they describe. A resume turn carries no text and gets none —
    a block would then be the whole message, which no extension asked for."""
    if not text:
        return text
    turn_context = ctx.capabilities.render("turn")
    return f"{turn_context}\n\n{text}" if turn_context else text


async def _stream_prompt(content: list[dict[str, Any]]) -> AsyncIterable[dict[str, Any]]:
    """One-shot streaming-input envelope carrying a multimodal user message."""
    yield {"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None}


@dataclass
class ClaudeAgentAdapter:
    """Serves a Claude agent: ``query()`` per turn, resumed from the conversation's session.

    ``tools`` are tools the application hands its agent itself, as ``ToolSpec``s — a declared
    sub-agent's ``tool_spec()``, so the agent can delegate to it. They ride the same
    in-process MCP server as the turn's capability tools.

    ``builtin_tools`` is which of Claude Code's own tools (Bash, Read, Write, WebFetch, ...) the
    model is offered. ``None`` leaves the SDK's default, which is all of them, on the machine the
    server runs on; ``[]`` offers none, which is what an agent answering people in a chat wants.
    The application's ``tools`` and the capability tools are offered either way.

    ``max_buffer_bytes`` is the largest single message the SDK reads from the CLI. Its 1 MiB default
    is smaller than one uploaded document, so the default here leaves room for a turn's attachments.
    """

    model: str
    system_prompt: str = CLAUDE_SYSTEM_PROMPT
    allowed_tools: list[str] = field(default_factory=list)
    max_turns: int = 8
    permission_mode: str = "bypassPermissions"
    tools: list[ToolSpec] = field(default_factory=list)
    builtin_tools: list[str] | None = None
    max_buffer_bytes: int = 64 * 1024 * 1024
    framework = "claude_agent"
    sdk: str = "claude_agent"
    # The SDK writes its own transcript: the app hands it a database-backed SessionStore per run
    # (ctx.session_store) and materializes no memory journal for it.
    memory_policy = MemoryPolicy.SELF_MANAGED
    # Anthropic content blocks exist for images and documents only (_content_blocks).
    attachment_kinds = frozenset({"image", "document"})

    def __post_init__(self) -> None:
        for tool in self.tools:
            if not isinstance(tool, ToolSpec):
                hint = "; pass a sub-agent as its .tool_spec()" if hasattr(tool, "tool_spec") else ""
                raise TypeError(f"ClaudeAgentAdapter.tools takes ToolSpecs, not {type(tool).__name__}{hint}")
        names = [tool.name for tool in self.tools]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"ClaudeAgentAdapter.tools has two tools named {', '.join(duplicates)}")

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        user = last_user_message(run_input)
        # Uploaded files ride the trailing user message as native Anthropic content blocks;
        # a multimodal message goes through the SDK's streaming-input envelope.
        # Context blocks an extension handed the model this turn: ``system`` ones
        # join the system prompt, ``turn`` ones ride ahead of this message's text.
        content = _content_blocks(run_input, _with_turn_context(ctx, user[1] if user else ""))
        prompt: str | AsyncIterable[dict[str, Any]] = content if isinstance(content, str) else _stream_prompt(content)
        system_context = ctx.capabilities.render("system")

        options_kwargs: dict = dict(
            model=self.model,
            system_prompt=f"{self.system_prompt}\n\n{system_context}" if system_context else self.system_prompt,
            allowed_tools=list(self.allowed_tools),
            max_turns=self.max_turns,
            permission_mode=self.permission_mode,
            include_partial_messages=True,  # token-level TEXT_MESSAGE/REASONING deltas
            # A served agent must not inherit the host machine's Claude settings (user/project
            # CLAUDE.md leaked into replies without this).
            setting_sources=[],
            # Nor the MCP servers of whoever signed the CLI in: a claude.ai account's connectors
            # (Slack, GitHub, mail) load regardless of setting_sources. They would hand a chat
            # agent that person's accounts, and their tool definitions alone (over 100k tokens on
            # a well-connected account) overflow a small model's context in the middle of a turn.
            # Only the servers this adapter passes are used.
            extra_args={"strict-mcp-config": None},
            max_buffer_size=self.max_buffer_bytes,
        )
        if self.builtin_tools is not None:
            options_kwargs["tools"] = list(self.builtin_tools)
        if ctx.session_store is not None:
            options_kwargs["session_store"] = ctx.session_store
        if ctx.session_id:
            options_kwargs["resume"] = ctx.session_id

        # The application's tools and the capability tools: Claude's only Python-tool mechanism is
        # an in-process MCP server, so (unlike Pydantic/OpenAI, whose agent carries its own tools)
        # wrap them here, per turn. No tools => no server, and the turn runs exactly as before.
        server, allowed = build_tools(ctx.capabilities, self.tools)
        if server is not None:
            # Same constant the allow-list names are built from — see connected_tools.SERVER_NAME.
            options_kwargs["mcp_servers"] = {SERVER_NAME: server}
            # `allowed_tools` is an allowlist, and an *empty* one means "no allowlist" — the SDK
            # only passes --allowedTools when the list is non-empty. So it may only be extended
            # when it already exists: filling an empty list with just the capability tools would
            # turn "every tool is permitted" into "only these are", silently disabling the model's
            # built-in tools the moment an extension hands one over.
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

            ctx.provider = "anthropic"
            ctx.model = mapper.last_model or self.model
            ctx.llm_calls = _llm_calls(result, ctx.model)
            usage = _usage_dict(result, result.session_id)
            usage["tool_calls"] = mapper.tool_calls
            ctx.usage = usage
            _check_result(result)
            ctx.memory_outcome = SelfManaged(session_id=result.session_id)

            yield usage_event(usage_by_model_from_calls(ctx.llm_calls, total_cost_usd=result.total_cost_usd))
            # Files a tool produced via rb2.emit_artifact, just before RUN_FINISHED.
            async for event in drain_artifacts(ctx):
                yield event
        finally:
            reset_artifact_sink(token)
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
