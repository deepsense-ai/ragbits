"""Talk to an application in a test: offline, in-process, on temporary storage.

    import rb2
    from rb2.testing import TestClient

    async def test_greets():
        async with TestClient(app) as client:
            reply = await client.send("Hi!")
            assert reply.finished
            assert "hello" in reply.text

            again = await client.send("And again?", conversation_id=reply.conversation_id)
            assert again.text

            record = await client.replay(reply.conversation_id)
            assert len(record["turns"]) == 2

The client runs turns through the same runtime seam every channel and ``POST /agui`` use
(:meth:`rb2.core.runtime.AgentRuntime.run_turn`), so a turn is authorized, recorded, given its
agent's memory and replayable exactly as it is when served. What it leaves out is the HTTP host:

- **No sign-in.** Each turn runs as a fixed principal (``user_id`` and ``tenant``) handed to the
  runtime directly. Nothing reads or sets ``RAGBITS_AUTH_DISABLED`` or any other process-wide
  switch, so two clients with different users can run side by side in one process.
- **Temporary storage.** Without ``database=``, each client opens a fresh embedded database in a
  temporary directory and removes it on exit. Pass a path to keep the record and reopen it with a
  second client.
- **Only the application's own extensions.** By default the client runs the extensions the
  application declared (``use``, ``configure``, ``add_channel``, ``set_app_config``, plus any
  installed one an agent pins or a feature flag names), not every package installed in the
  environment. Pass ``installed=True`` to resolve them as the server does, or ``extensions=`` to
  pin an exact set.
- **Nothing long-lived starts.** Channel ``start`` tasks (socket connections to Slack and the like),
  extension and mount lifespans and background tasks are not entered. A turn hook that reads an
  extension's lifespan state needs the HTTP host; test it there.
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    CustomEvent,
    Interrupt,
    ResumeEntry,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    TextMessageChunkEvent,
    TextMessageContentEvent,
    TextMessageStartEvent,
    UserMessage,
)

from rb2.core.adapter import AgentAdapter
from rb2.core.events import new_id
from rb2.core.extension import Extension, roster_from
from rb2.core.principal import Principal
from rb2.core.registration import AdapterRegistration, build_adapters_for, rosters_for
from rb2.core.runtime import AgentRuntime
from rb2.db import Database
from rb2.serve.agui import AGUI_TURN_CHANNEL
from rb2.serve.application import RagbitsApp
from rb2.serve.configuration import ApplicationConfig

__all__ = ["Reply", "TestClient", "TurnFailed"]

#: How long :meth:`TestClient.send` waits for one turn before cancelling it.
DEFAULT_TURN_TIMEOUT_S = 30.0


def _event_type(event: BaseEvent) -> str:
    kind = event.type
    return str(getattr(kind, "value", kind))


@dataclass(frozen=True)
class Reply:
    """One turn as the client saw it: the typed AG-UI events, in the order they were delivered.

    ``text`` and ``messages`` read the assistant's text out of the stream; ``error``,
    ``finished`` and ``interrupts`` say how the run ended.
    """

    conversation_id: str
    run_id: str
    events: tuple[BaseEvent, ...]

    @property
    def types(self) -> list[str]:
        """The event types in order, such as ``["RUN_STARTED", ..., "RUN_FINISHED"]``."""
        return [_event_type(event) for event in self.events]

    @property
    def messages(self) -> list[str]:
        """The text of each assistant message, in the order the messages started."""
        texts: dict[str, list[str]] = {}
        roles: dict[str, str] = {}
        anonymous = 0
        for event in self.events:
            if isinstance(event, TextMessageStartEvent):
                roles[event.message_id] = event.role
                texts.setdefault(event.message_id, [])
            elif isinstance(event, TextMessageContentEvent):
                texts.setdefault(event.message_id, []).append(event.delta)
            elif isinstance(event, TextMessageChunkEvent):
                message_id = event.message_id
                if message_id is None:
                    message_id = f"\0chunk-{anonymous}"
                    anonymous += 1
                if event.role is not None:
                    roles.setdefault(message_id, event.role)
                texts.setdefault(message_id, []).append(event.delta or "")
        return ["".join(parts) for message_id, parts in texts.items() if roles.get(message_id, "assistant") != "user"]

    @property
    def text(self) -> str:
        """Every assistant message's text, separated by a blank line."""
        return "\n\n".join(message for message in self.messages if message)

    @property
    def error(self) -> RunErrorEvent | None:
        """The ``RUN_ERROR`` that ended the turn, or ``None``."""
        return next((event for event in self.events if isinstance(event, RunErrorEvent)), None)

    @property
    def finished(self) -> bool:
        """Whether the run reached ``RUN_FINISHED`` without a ``RUN_ERROR``."""
        return self.error is None and any(isinstance(event, RunFinishedEvent) for event in self.events)

    @property
    def interrupts(self) -> list[Interrupt]:
        """What the run stopped to ask, from its ``RUN_FINISHED`` outcome; answer with
        :meth:`TestClient.resume`."""
        for event in reversed(self.events):
            if isinstance(event, RunFinishedEvent):
                outcome = getattr(event, "outcome", None)
                if outcome is not None and getattr(outcome, "type", None) == "interrupt":
                    return list(getattr(outcome, "interrupts", None) or [])
                return []
        return []

    def custom(self, name: str) -> list[Any]:
        """The values of every ``CUSTOM`` event called ``name``, in order."""
        return [event.value for event in self.events if isinstance(event, CustomEvent) and event.name == name]

    def raise_for_error(self) -> Reply:
        """Return this reply, or raise :class:`TurnFailed` when the turn did not finish."""
        if not self.finished:
            raise TurnFailed(self)
        return self


class TurnFailed(AssertionError):
    """A turn ended with ``RUN_ERROR`` or without ``RUN_FINISHED``; ``reply`` holds what it sent."""

    def __init__(self, reply: Reply) -> None:
        self.reply = reply
        error = reply.error
        self.code: str | None = error.code if error is not None else None
        detail = f"{error.code or 'error'}: {error.message}" if error is not None else "no RUN_FINISHED"
        super().__init__(f"turn in conversation {reply.conversation_id!r} failed ({detail})")


def _without_channel_start(extension: Extension) -> Extension:
    """The same extension, minus the long-lived task its channel would start."""
    if extension.channel is None or extension.channel.start is None:
        return extension
    copy = Extension(
        extension.id,
        turn=extension.turn,
        data=extension.data,
        server=extension.server,
        console=extension.console,
        policy=extension.policy,
        surfaces=extension.surfaces,
        channel=replace(extension.channel, start=None),
        theme=extension.theme,
    )
    copy.source = extension.source
    return copy


def _pending_from_replay(record: Mapping[str, Any] | None) -> list[str]:
    """The interrupt ids the last recorded turn of a conversation finished on."""
    turns = (record or {}).get("turns") or []
    if not turns:
        return []
    for event in reversed(turns[-1].get("events") or []):
        if event.get("type") == "RUN_FINISHED":
            outcome = event.get("outcome") or {}
            if outcome.get("type") != "interrupt":
                return []
            return [item["id"] for item in outcome.get("interrupts") or [] if isinstance(item, Mapping)]
    return []


class TestClient:
    """An application's conversations, run in-process for a test. Use it as an async context.

    ``agent`` is the agent :meth:`send` talks to when it names none; it may be omitted when the
    application registers exactly one. ``adapters`` replaces registrations by name, as
    :meth:`RagbitsApp.fastapi` does, which is how a test swaps a model for a stub. ``user_id`` and
    ``tenant`` are who every turn runs as. ``database`` is the embedded database file to use; by
    default a temporary one is created and removed on exit. ``channel`` is the channel id turns are
    stamped with, ``"web"`` like ``POST /agui``. ``timeout`` bounds each turn, in seconds.
    """

    # Not a pytest test class, whatever its name says.
    __test__ = False

    def __init__(
        self,
        app: RagbitsApp,
        *,
        agent: str | None = None,
        adapters: Mapping[str, AgentAdapter] | None = None,
        user_id: str = "test-user",
        tenant: str = "test-tenant",
        database: str | Path | None = None,
        extensions: Mapping[str, Extension] | None = None,
        installed: bool = False,
        channel: str = AGUI_TURN_CHANNEL,
        timeout: float | None = DEFAULT_TURN_TIMEOUT_S,
    ) -> None:
        if not isinstance(app, RagbitsApp):
            raise TypeError(f"TestClient takes a RagbitsApp, got {type(app).__name__}")
        if extensions is not None and installed:
            raise ValueError("Pass either extensions or installed=True, not both")
        if not user_id:
            raise ValueError("user_id must not be empty")
        if not tenant:
            raise ValueError("tenant must not be empty")
        if timeout is not None and timeout <= 0:
            raise ValueError(f"timeout must be positive, got {timeout!r}")
        self.app = app
        self.principal = Principal(user_id=user_id, tenant_key=tenant)
        self.channel = channel
        self.timeout = timeout
        self._agent = agent
        self._adapter_overrides = dict(adapters) if adapters is not None else None
        self._database_path = Path(database) if database is not None else None
        self._extensions = dict(extensions) if extensions is not None else None
        self._installed = installed
        self._runtime: AgentRuntime | None = None
        self._resources: contextlib.AsyncExitStack | None = None
        self._last_conversation: str | None = None
        self._last_reply: dict[str, Reply] = {}
        self._last_user: dict[str, UserMessage] = {}

    # --- lifecycle --------------------------------------------------------------------------

    def _build_runtime(self) -> tuple[AgentRuntime, str | None]:
        """Resolve the application as its server would, without opening anything."""
        app = self.app
        registry = app.agents()
        if self._adapter_overrides is not None:
            if not self._adapter_overrides:
                registry.clear()
            for name, adapter in self._adapter_overrides.items():
                previous = registry.get(name)
                registry[name] = AdapterRegistration(name, adapter, previous.roster if previous else roster_from())
        if self._extensions is not None:
            chosen: dict[str, Extension] = self._extensions
        elif self._installed:
            chosen = app._resolve_extensions()
        else:
            # The application's own declarations only: what is installed in the test environment
            # must not change what the test runs.
            # An installed extension the application names itself (an agent's pin, a feature
            # flag) is a declaration too, and is resolved as the server would resolve it.
            disabled = app._disabled_extensions
            chosen = {ext_id: ext for ext_id, ext in app._extension_overrides.items() if ext_id not in disabled}
            named = {ext_id for registration in registry.values() for ext_id in registration.roster.extensions}
            named.update(app.feature_flags())
            if missing := named - set(chosen):
                installed = app._resolve_extensions()
                chosen.update({ext_id: installed[ext_id] for ext_id in missing if ext_id in installed})
        # Let synchronous configure hooks see the effective agents, as the HTTP build does.
        token = app._build_registry.set(registry)
        try:
            config = ApplicationConfig.resolve(
                application=app,
                extensions=chosen,
                adapters=build_adapters_for(registry),
                erase_usage="tombstone",
                classify_inline=app._epilogue_classify_inline,
            )
        finally:
            app._build_registry.reset(token)
        extensions = {ext_id: _without_channel_start(ext) for ext_id, ext in config.extensions.items()}
        runtime = AgentRuntime(
            adapters=config.adapters,
            extensions=extensions,
            rosters=rosters_for(registry),
            epilogue=list(app._epilogue),
            epilogue_budget_s=app._epilogue_budget_s,
            after_reply=list(app._after_reply),
            erase_usage=config.erase_usage,
            uploads_enabled=app.uploads_enabled(),
            upload_limits=app.upload_limits(),
            feature_flags=app.feature_flags(),
        )
        agent = self._agent
        if agent is None and len(config.adapters) == 1:
            agent = next(iter(config.adapters))
        if agent is not None and agent not in config.adapters:
            raise ValueError(f"agent {agent!r} is not registered; registered: {sorted(config.adapters)}")
        return runtime, agent

    async def __aenter__(self) -> TestClient:
        if self._resources is not None:
            raise RuntimeError("this TestClient is already open")
        runtime, self._agent = self._build_runtime()
        async with contextlib.AsyncExitStack() as resources:
            if self._database_path is not None:
                path = self._database_path
            else:
                directory = resources.enter_context(tempfile.TemporaryDirectory(prefix="rb2-testing-"))
                path = Path(directory) / "ragbits.redb"
            await resources.enter_async_context(runtime.lifespan(lambda: Database.open(path)))
            self._runtime = runtime
            self._resources = resources.pop_all()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        resources, self._resources = self._resources, None
        self._runtime = None
        if resources is not None:
            await resources.__aexit__(*exc_info)

    @property
    def runtime(self) -> AgentRuntime:
        """The open runtime, for what this client does not wrap."""
        if self._runtime is None:
            raise RuntimeError("TestClient is not open; use it as `async with TestClient(app) as client`")
        return self._runtime

    # --- turns ------------------------------------------------------------------------------

    def _agent_name(self, agent: str | None) -> str:
        name = agent or self._agent
        if name is None:
            raise ValueError("this application registers several agents; pass agent=")
        return name

    async def _run(self, run_input: RunAgentInput) -> Reply:
        handle = await self.runtime.run_turn(self.principal, run_input, channel=self.channel)

        async def collect() -> list[BaseEvent]:
            return [event async for event in handle]

        try:
            events = await asyncio.wait_for(collect(), self.timeout)
        except BaseException:
            handle.cancel()
            raise
        reply = Reply(conversation_id=run_input.thread_id, run_id=run_input.run_id, events=tuple(events))
        self._last_conversation = run_input.thread_id
        self._last_reply[run_input.thread_id] = reply
        return reply

    async def send(
        self,
        text: str,
        *,
        conversation_id: str | None = None,
        agent: str | None = None,
        forwarded_props: Mapping[str, Any] | None = None,
    ) -> Reply:
        """Send one user message and wait for the whole turn.

        Without ``conversation_id`` a new conversation starts; pass a reply's
        ``conversation_id`` to continue it. ``forwarded_props`` are merged under the agent name.
        A refused or failed turn is returned with its ``RUN_ERROR``; call
        :meth:`Reply.raise_for_error` to fail on it.
        """
        if not isinstance(text, str):
            raise TypeError(f"text must be a str, got {type(text).__name__}")
        message = UserMessage(id=new_id(), content=text)
        thread = conversation_id or new_id()
        props = {**(forwarded_props or {}), "agent": self._agent_name(agent)}
        run_input = RunAgentInput(
            thread_id=thread,
            run_id=new_id(),
            messages=[message],
            state={},
            tools=[],
            context=[],
            forwarded_props=props,
        )
        self._last_user[thread] = message
        return await self._run(run_input)

    async def resume(
        self,
        conversation_id: str | None = None,
        *,
        approved: bool = True,
        answers: Mapping[str, Any] | None = None,
        agent: str | None = None,
    ) -> Reply:
        """Answer the interrupts the conversation's last turn stopped on, as the chat UI does.

        Each pending interrupt is resolved with ``{"approved": approved}``, unless ``answers``
        maps its id to another payload (a choice from its ``response_schema``). Without
        ``conversation_id`` the conversation of the last turn is resumed. A conversation with no
        pending interrupt raises ``ValueError``.
        """
        thread = conversation_id or self._last_conversation
        if thread is None:
            raise ValueError("no conversation to resume; pass conversation_id=")
        last = self._last_reply.get(thread)
        if last is not None:
            pending = [interrupt.id for interrupt in last.interrupts]
        else:
            # A conversation started by another client on the same database.
            pending = _pending_from_replay(await self.replay(thread))
        if not pending:
            raise ValueError(f"conversation {thread!r} has no pending interrupt to resume")
        given = dict(answers or {})
        if unknown := sorted(set(given) - set(pending)):
            raise ValueError(f"answers name interrupts the conversation is not waiting on: {unknown}")
        entries = [
            ResumeEntry(
                interrupt_id=interrupt_id,
                status="resolved",
                payload=given[interrupt_id] if interrupt_id in given else {"approved": approved},
            )
            for interrupt_id in pending
        ]
        previous = self._last_user.get(thread)
        run_input = RunAgentInput(
            thread_id=thread,
            run_id=new_id(),
            messages=[previous] if previous is not None else [],
            state={},
            tools=[],
            context=[],
            forwarded_props={"agent": self._agent_name(agent)},
            resume=entries,
        )
        return await self._run(run_input)

    # --- reads ------------------------------------------------------------------------------

    async def replay(self, conversation_id: str) -> dict[str, Any] | None:
        """The conversation's record, turn by turn, as ``GET /api/conversations/replay`` returns
        it; ``None`` when this client's user may not read it."""
        return await self.runtime.read_conversation(self.principal, conversation_id)

    async def conversations(self) -> list[dict[str, Any]]:
        """This client's user's conversations, latest first, as ``GET /api/conversations``
        lists them."""
        listed = await self.runtime.list_conversations(self.principal)
        return list(listed.get("conversations", []))

    async def erase(self, conversation_id: str) -> bool:
        """Erase a conversation as its owner would; ``False`` when there was nothing to erase."""
        return await self.runtime.erase_conversation(self.principal, conversation_id)
