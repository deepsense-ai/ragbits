"""Pi coding agent adapter: ``pi --mode rpc``, one process per turn, Pi's session journalled.

Pi (pi.dev, the ``pi`` CLI) has no Python SDK; its headless interface is RPC mode — JSON commands
on stdin, agent events on stdout. A turn here is (ADR 0249):

1. materialise the conversation's stored Pi session as a working-copy session file
   (``session.write_session``) and write the turn's tool manifest and system-prompt files;
2. start ``pi --mode rpc --session <copy> -e <ragbits tool bridge>`` with the configured model
   provider, model and thinking level, isolated from the host's own Pi setup (no discovered
   extensions, skills, prompt templates, themes, context files or project-local resources);
3. send one ``prompt`` and map every event to AG-UI (``mapper.PiAguiMapper``) until
   ``agent_settled``, answering the bridge's tool calls (``connected_tools.ToolBridge``) as they
   arrive;
4. close the process, read the copy back and journal what Pi appended (``session.turn_outcome``).

Continuation is therefore Pi's own — it resumes the session file — but durable in ragbits's storage:
the memory journal holds the session's lines, so a conversation resumes after a restart, on another
machine or with the scratch directory gone. The adapter stays on the default ``JOURNALLED`` memory
policy and ignores ``ctx.session_id``.

**Model provider and login.** ``provider``/``model``/``thinking`` are Pi's own flags. Pi resolves
credentials itself — an API key from the environment, or the user's subscription login stored by
``pi`` under ``~/.pi/agent/auth.json`` (``/login`` in interactive Pi; ``pi auth check --provider
<p>`` reports readiness) — so ``provider="anthropic"`` runs on a Claude subscription and
``provider="openai-codex"`` on a ChatGPT one, with no key in the ragbits process.

**One process per turn** is what makes cancellation, crashes and concurrency simple: a stop sends
Pi's ``abort`` and closes the process; a crash fails only its own turn and the next turn starts a
fresh process from the journal; concurrent conversations are concurrent processes. Pi starts in a
fraction of a second, which a model call dwarfs.

Lifecycle events (RUN_STARTED/RUN_FINISHED) are emitted here: the mapper covers message content
only. Pi echoes the user prompt as a ``message`` event, which the mapper ignores — the app-side event
log gets the user message from the run input.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import shutil
import tempfile
import uuid
import weakref
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ag_ui.core import BaseEvent, RunAgentInput, RunFinishedEvent, RunStartedEvent
from rb2.adapter import (
    ArtifactSink,
    ContextWindowExceededError,
    MemoryStamp,
    NoMemory,
    NoMemoryReason,
    TurnContext,
    attachment_parts,
    drain_artifacts,
    last_user_message,
    require_screenable_path,
    reset_artifact_sink,
    sdk_version,
    set_artifact_sink,
    usage_by_model_from_calls,
    usage_event,
)

from .connected_tools import CALL_TITLE, EXTENSION_PATH, MANIFEST_ENV, ToolBridge, tool_manifest
from .mapper import PiAguiMapper
from .rpc import PiProcess, PiProcessError
from .session import Entries, interrupted_entries, load_entries, read_session, session_id, turn_outcome, write_session

logger = logging.getLogger("serve")

#: Stamped onto every journal row: the entries are Pi session lines, in the format of the Pi that
#: wrote them. Pi is a CLI, not a Python distribution, so the version is this adapter's — the
#: session header's own ``version`` field carries Pi's format version inside the payload.
_STAMP = MemoryStamp(sdk="pi", version=sdk_version("rb2-adapters-pi"))

_OVERFLOW = (
    "The conversation no longer fits the model's context window, and Pi could not compact it. "
    "Please start a new conversation."
)

#: Pi's dialog methods — they block until the client answers, so an unexpected one is cancelled.
_DIALOGS = frozenset({"select", "confirm", "input", "editor"})


class PiTurnError(RuntimeError):
    """The turn reached Pi and failed there — a provider error, an expired login, a refused prompt."""


@dataclass(frozen=True)
class _Workspace:
    """Where one turn's files live: the session working copy, the scratch files, Pi's cwd."""

    session_path: Path
    scratch: Path
    cwd: Path


@dataclass
class PiAgentAdapter:
    """Serves the Pi coding agent (``pi --mode rpc``) as a ragbits agent.

    Every field is optional: with none set, Pi runs on its own default provider and model (from
    ``~/.pi/agent/settings.json``) with its default coding system prompt and no built-in tools —
    only the turn's capability tools.
    """

    #: Pi's ``--provider`` — ``"anthropic"`` (a Claude subscription or API key), ``"openai-codex"``
    #: (a ChatGPT subscription), ``"openai"``, ``"google"``, … ``None`` lets Pi pick its default.
    provider: str | None = None
    #: Pi's ``--model`` — an id or pattern, optionally ``provider/id``.
    model: str | None = None
    #: Pi's ``--thinking`` level: ``off``, ``minimal``, ``low``, ``medium``, ``high``, ``xhigh``, ``max``.
    thinking: str | None = None
    #: Replaces Pi's default coding-assistant prompt. The turn's ``system`` context blocks are
    #: appended either way (ADR 0038).
    system_prompt: str | None = None
    #: Pi's built-in tools (``read``, ``bash``, ``edit``, ``write``, ``grep``, ``find``, ``ls``).
    #: ``()`` — the default — enables none: a served agent does not get a shell on the server unless
    #: asked. A list enables exactly those; ``None`` keeps Pi's own default set. The turn's
    #: capability tools are always enabled.
    tools: Sequence[str] | None = ()
    #: The directory Pi works in — where its built-in tools read and write. ``None`` gives each turn
    #: an empty scratch directory, removed afterwards.
    cwd: str | os.PathLike[str] | None = None
    #: Keep each conversation's working-copy session file here, named by the conversation, so it can
    #: be opened with ``pi --session <file>``. It is a copy: every turn rewrites it from the journal.
    #: ``None`` keeps it in the turn's scratch directory.
    session_dir: str | os.PathLike[str] | None = None
    #: Load ``AGENTS.md`` / ``CLAUDE.md`` the way interactive Pi does (from ``cwd`` upward and from
    #: ``~/.pi/agent``). Off by default: a served agent must not pick up the host's instructions.
    context_files: bool = False
    #: How to run Pi — the executable and any leading arguments.
    command: Sequence[str] = ("pi",)
    #: Appended to the command line as-is (``["--offline"]``, ``["--models", "..."]``).
    extra_args: Sequence[str] = ()
    #: Added to the environment Pi runs with (an API key, ``PI_CODING_AGENT_DIR``).
    env: Mapping[str, str] | None = None
    #: How long a stopped turn waits for Pi to acknowledge ``abort`` before closing it anyway.
    abort_timeout: float = 5.0
    #: How long closing waits after EOF and again after SIGTERM before SIGKILL.
    shutdown_grace: float = 3.0

    sdk = "pi"
    # memory_policy stays JOURNALLED: the journal holds the Pi session's lines (session.py).

    _locks: weakref.WeakValueDictionary[str, asyncio.Lock] = field(
        default_factory=weakref.WeakValueDictionary, init=False, repr=False, compare=False
    )

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        # The stored session is the sole continuation source (ADR 0002): only the turn's newest user
        # message comes off the run input, the rest of run_input.messages being the frontend
        # replaying history the session already holds.
        prior = load_entries(ctx.memory)
        user = last_user_message(run_input)
        message, images = _prompt(run_input, _with_turn_context(ctx, user[1] if user else ""))
        if not message.strip() and not images:
            # A resume run carries no new input (ADR 0005) and Pi has no confirmation to resume.
            ctx.memory_outcome = NoMemory(reason=NoMemoryReason.NOTHING_RAN)
            yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)
            return

        mapper = PiAguiMapper()
        bridge = ToolBridge(ctx.capabilities.tools)
        # Set before any tool task starts: tasks copy the context, so a tool's emit_artifact lands here.
        token = set_artifact_sink(ArtifactSink())
        tool_tasks: set[asyncio.Task[None]] = set()
        try:
            async with self._workspace(ctx) as workspace:
                write_session(workspace.session_path, prior, workspace.cwd)
                argv, env = self._command(ctx, workspace, bridge)
                process = PiProcess(argv, cwd=workspace.cwd, env=env)
                try:
                    await process.start()
                    prompt: dict[str, Any] = {"type": "prompt", "message": message}
                    if images:
                        prompt["images"] = images
                    await process.request(prompt)
                    while (record := await process.next_record()) is not None:
                        if record.get("type") == "extension_ui_request":
                            self._answer_ui_request(process, bridge, record, tool_tasks)
                            continue
                        for event in mapper.map(record):
                            yield event
                        if mapper.settled:
                            break
                    if not mapper.settled:
                        await process.close(grace=self.shutdown_grace)
                        raise PiProcessError(process.exit_message("the Pi process exited mid-turn"))
                except (asyncio.CancelledError, GeneratorExit):
                    # The consumer stopped the turn (ADR 0013): stop Pi's work, keep the user's
                    # message, never the reply.
                    await self._abort(process)
                    current = await self._finish(process, workspace)
                    kept = interrupted_entries(prior, current)
                    if len(kept) > len(prior):
                        ctx.memory_outcome = turn_outcome(prior, kept, _STAMP)
                    self._bill(ctx, mapper, session_id(current) or session_id(prior))
                    raise
                except Exception:
                    # Whatever Pi wrote is its own record of the turn, and safe to keep: Pi leaves
                    # failed and aborted messages out of the model's context.
                    current = await self._finish(process, workspace)
                    if current:
                        ctx.memory_outcome = turn_outcome(prior, current, _STAMP)
                    self._bill(ctx, mapper, session_id(current) or session_id(prior))
                    raise
                current = await self._finish(process, workspace)

            ctx.memory_outcome = turn_outcome(prior, current, _STAMP)
            self._bill(ctx, mapper, session_id(current))
            if mapper.stop_reason in ("error", "aborted"):
                if mapper.overflow_failed:
                    raise ContextWindowExceededError(_OVERFLOW)
                raise PiTurnError(mapper.error_message or f"the Pi turn ended with stop reason {mapper.stop_reason!r}")

            usage = usage_by_model_from_calls(ctx.llm_calls, total_cost_usd=ctx.usage.get("total_cost_usd"))
            yield usage_event(usage)
            # Files a tool produced via rb2.emit_artifact, just before RUN_FINISHED — drained while
            # the turn's sink is still the ambient one.
            async for event in drain_artifacts(ctx):
                yield event
        finally:
            for task in tool_tasks:
                task.cancel()
            reset_artifact_sink(token)
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

    # --- the process --------------------------------------------------------------------------------

    def _command(self, ctx: TurnContext, workspace: _Workspace, bridge: ToolBridge) -> tuple[list[str], dict[str, str]]:
        require_screenable_path(opaque=self.tools is None or bool(self.tools) or bool(self.extra_args))
        argv = [
            *self.command,
            "--mode",
            "rpc",
            "--session",
            str(workspace.session_path),
            # Isolation from the host's own Pi setup: only the ragbits tool bridge is loaded.
            "--no-extensions",
            "-e",
            str(EXTENSION_PATH),
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--no-approve",
        ]
        if not self.context_files:
            argv.append("--no-context-files")
        if self.provider:
            argv += ["--provider", self.provider]
        if self.model:
            argv += ["--model", self.model]
        if self.thinking:
            argv += ["--thinking", self.thinking]
        # Prompts go through files: Pi accepts a path for either flag, and a capability's context
        # can outgrow what one command-line argument may carry.
        if self.system_prompt:
            argv += ["--system-prompt", str(_write(workspace.scratch / "system.md", self.system_prompt))]
        system_context = ctx.capabilities.render("system")
        if system_context:
            argv += ["--append-system-prompt", str(_write(workspace.scratch / "context.md", system_context))]
        if self.tools is not None:
            if self.tools:
                # Pi's allowlist covers extension tools too, so the bridge's must be named in it.
                argv += ["--tools", ",".join([*self.tools, *bridge.names])]
            else:
                argv.append("--no-builtin-tools")
        argv += list(self.extra_args)

        env: dict[str, str] = {**os.environ, **(self.env or {})}
        env.pop(MANIFEST_ENV, None)
        if bridge:
            manifest = tool_manifest(ctx.capabilities.tools)
            env[MANIFEST_ENV] = str(_write(workspace.scratch / "tools.json", json.dumps(manifest)))
            logger.info("Attaching %d capability tool(s) to the Pi turn: %s", len(manifest), bridge.names)
        return argv, env

    def _answer_ui_request(
        self, process: PiProcess, bridge: ToolBridge, record: dict[str, Any], tasks: set[asyncio.Task[None]]
    ) -> None:
        """Answer an extension UI request on its own task, so events keep flowing meanwhile.

        A tool call can take as long as the tool does, and Pi runs sibling calls in parallel — each
        gets a task. Any other dialog is cancelled at once: nothing but the bridge is loaded, and a
        dialog left unanswered would block Pi forever. Fire-and-forget requests need no answer.
        """
        method = record.get("method")
        if method == "input" and record.get("title") == CALL_TITLE:
            coro = self._run_tool(process, bridge, record)
        elif method in _DIALOGS:
            coro = _reply(process, {"type": "extension_ui_response", "id": record.get("id"), "cancelled": True})
        else:
            return
        task = asyncio.create_task(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _run_tool(self, process: PiProcess, bridge: ToolBridge, record: dict[str, Any]) -> None:
        try:
            request = json.loads(record.get("placeholder") or "{}")
        except ValueError:
            request = {}
        answer = await bridge.answer(request if isinstance(request, dict) else {})
        await _reply(process, {"type": "extension_ui_response", "id": record.get("id"), "value": json.dumps(answer)})

    async def _abort(self, process: PiProcess) -> None:
        """Ask Pi to stop; its ``abort`` answers once the session is idle and the stop is recorded."""
        if process.returncode is not None:
            return
        with contextlib.suppress(PiProcessError, asyncio.TimeoutError):
            await process.request({"type": "abort"}, timeout=self.abort_timeout)

    async def _finish(self, process: PiProcess, workspace: _Workspace) -> Entries:
        """Close the process and read the session it left behind."""
        await process.close(grace=self.shutdown_grace)
        return read_session(workspace.session_path)

    @contextlib.asynccontextmanager
    async def _workspace(self, ctx: TurnContext) -> AsyncIterator[_Workspace]:
        scratch = Path(tempfile.mkdtemp(prefix="ragbits-pi-"))
        try:
            cwd = Path(self.cwd) if self.cwd is not None else scratch / "work"
            cwd.mkdir(parents=True, exist_ok=True)
            if self.session_dir is None:
                yield _Workspace(session_path=scratch / "session.jsonl", scratch=scratch, cwd=cwd)
                return
            name = uuid.uuid5(uuid.NAMESPACE_URL, f"ragbits-pi:{ctx.tenant_id}:{ctx.conversation_id}")
            session_path = Path(self.session_dir) / f"{name}.jsonl"
            # Two turns of one conversation in this process must not share the copy at once.
            lock = self._locks.get(str(session_path))
            if lock is None:
                lock = self._locks[str(session_path)] = asyncio.Lock()
            async with lock:
                yield _Workspace(session_path=session_path, scratch=scratch, cwd=cwd)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    # --- usage --------------------------------------------------------------------------------------

    def _bill(self, ctx: TurnContext, mapper: PiAguiMapper, sid: str | None) -> None:
        """Fill provider, model, model calls and usage from what the turn's messages reported."""
        ctx.provider = mapper.last_provider or self.provider
        ctx.model = mapper.last_model or self.model
        ctx.llm_calls = list(_llm_calls(mapper, ctx.model))
        cost = [_cost(call["raw"]) for call in ctx.llm_calls]
        known = [value for value in cost if value is not None]
        input_tokens = sum(call["input_tokens"] for call in ctx.llm_calls)
        output_tokens = sum(call["output_tokens"] for call in ctx.llm_calls)
        ctx.usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "cached_tokens": sum(call["cached_tokens"] or 0 for call in ctx.llm_calls),
            "cache_creation_input_tokens": sum(call["cache_write_tokens"] or 0 for call in ctx.llm_calls),
            # Pi prices every call from its model catalog. On a subscription login nothing is billed
            # per token, so this is what the turn would have cost on the API.
            "total_cost_usd": sum(known) if known else None,
            "num_turns": len(mapper.assistant_messages),
            "session_id": sid,
            "tool_calls": mapper.tool_calls,
        }


# --- helpers --------------------------------------------------------------------------------------


def _llm_calls(mapper: PiAguiMapper, fallback_model: str | None) -> Iterator[dict[str, Any]]:
    """One normalised row per model call: each assistant message, and each compaction summary.

    Pi reports usage per assistant message — one provider request — so this is the finest grain
    any adapter reports. ``input`` already excludes cache reads (Pi normalises every provider to
    that), matching the Anthropic semantics the rows assume. A message with no usage at all (a
    request that failed before the provider answered) is not a model call worth a row.
    """
    for message in mapper.assistant_messages:
        usage = message.get("usage") or {}
        if not any(usage.get(key) for key in ("input", "output", "cacheRead", "cacheWrite")):
            continue
        row = _row(message.get("provider") or mapper.last_provider, message.get("model") or fallback_model, usage)
        if message.get("responseId"):
            row["provider_response_id"] = message["responseId"]
        yield row
    for usage in mapper.compaction_usage:
        yield _row(mapper.last_provider, fallback_model, {**usage, "kind": "compaction"})


def _row(provider: str | None, model: str | None, usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": provider,
        "model": model,
        "input_tokens": usage.get("input") or 0,
        "output_tokens": usage.get("output") or 0,
        "cached_tokens": usage.get("cacheRead"),
        "cache_write_tokens": usage.get("cacheWrite"),
        "raw": usage,
    }


def _cost(usage: dict[str, Any]) -> float | None:
    cost = usage.get("cost")
    if isinstance(cost, dict) and isinstance(cost.get("total"), (int, float)):
        return float(cost["total"])
    return None


async def _reply(process: PiProcess, response: dict[str, Any]) -> None:
    # The process may already be gone (a stop, a crash); its record of the turn is then final.
    with contextlib.suppress(PiProcessError):
        await process.send(response)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _with_turn_context(ctx: TurnContext, text: str) -> str:
    """The user's text with this turn's ``turn``-placed context blocks ahead of it (ADR 0038).

    Ahead, not behind: the blocks describe the message, so the model reads them first. A run with no
    text gets none — a block would then be the whole message, which no extension asked for."""
    if not text:
        return text
    turn_context = ctx.capabilities.render("turn")
    return f"{turn_context}\n\n{text}" if turn_context else text


def _prompt(run_input: RunAgentInput, text: str) -> tuple[str, list[dict[str, Any]]]:
    """The ``prompt`` command's ``message`` and ``images`` for the trailing user message.

    Pi takes images natively (base64 ``ImageContent``) and has no document input, so an uploaded
    text document is inlined into the message as a fenced block and anything else — a PDF, audio,
    an image by URL — is dropped with a warning. Uploads ride the trailing user message (ADR 0005).
    """
    images: list[dict[str, Any]] = []
    documents: list[str] = []
    for part in attachment_parts(run_input):
        source = part.source
        mime = source.mime_type or "application/octet-stream"
        if source.type != "data":
            logger.warning("dropping a %s input part given by URL: Pi takes inline data only", part.type)
        elif part.type == "image":
            images.append({"type": "image", "data": _b64(source.value), "mimeType": mime})
        elif part.type == "document" and mime.startswith("text/"):
            body = base64.b64decode(_b64(source.value)).decode("utf-8", "replace")
            documents.append(f"<document name={json.dumps(_filename(part))}>\n{body}\n</document>")
        else:
            logger.warning("dropping unsupported Pi input part of type %r (%s)", part.type, mime)
    message = "\n\n".join(chunk for chunk in (*documents, text) if chunk)
    return message, images


def _b64(value: str) -> str:
    """Raw base64 (strip a ``data:...;base64,`` prefix if present)."""
    if value.startswith("data:") and ";base64," in value:
        return value.split(";base64,", 1)[1]
    return value


def _filename(part: Any) -> str:
    metadata = getattr(part, "metadata", None)
    if isinstance(metadata, dict) and (metadata.get("name") or metadata.get("filename")):
        return str(metadata.get("name") or metadata.get("filename"))
    return "upload"
