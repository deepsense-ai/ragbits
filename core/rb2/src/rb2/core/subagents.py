"""Sub-agents: an agent declared once in its own SDK, called by another agent, watched while it works.

An orchestrating agent that delegates — one researcher per question, a critic over a draft — used to
do it by hand: run the inner agent inside a tool, emit a ``SUBAGENTS`` progress card row by row,
bill its model calls itself, and hand the model whatever text came back. The
user saw a status line; nobody saw what the sub-agent did.

**A sub-agent is declared from the SDK's own agent object.** :func:`declare_subagent` (or
``RagbitsApp.subagent``, which also registers it for the console) takes a Pydantic AI ``Agent``, an
OpenAI Agents ``Agent``, or anything an installed adapter's driver accepts, plus a name, a
description and an input type. Its output type is the SDK agent's own (``output_type=``): a
sub-agent answers with **structured output**, and that object is what its caller gets back.

**Calling it is a run nested in the turn.** :meth:`SubagentDeclaration.run` drives the SDK agent
through its adapter's :class:`SubagentDriver` and streams the run as a full AG-UI run —
``RUN_STARTED`` (naming the turn's run as ``parentRunId``) … ``RUN_FINISHED`` with the structured
output as ``result`` — each event wrapped in one ``ragbits.subagent`` CUSTOM event, so no consumer
mistakes the inner lifecycle for the turn's. The envelope's start names the sub-agent, its
framework, its validated input and, when an adapter edge said, the tool call that delegated to it
(``parentToolCallId``). A sub-agent that itself calls a sub-agent nests: the inner run's envelopes
travel inside the outer sub-run's stream. The runtime streams the envelopes as they are emitted,
while the delegating tool call is still running (``wake_on_push``), and logs them like any
wire event, so a replay shows the same run.

**As a tool** it is :meth:`SubagentDeclaration.tool_spec` — a ``ToolSpec`` over the same declared
contract (input schema, output schema), guarded like any tool — or an adapter's ``subagent_tool``,
which also tells the run its tool call id.

**Its model calls bill the turn** (``purpose="subagent"``, ``agent_id`` its name) through
``rb2.record_llm_calls``; outside a turn they bill nothing.

**Drivers are the adapters'.** Core owns the seam (:class:`SubagentDriver`) and never an SDK: each
adapter module may expose a ``subagent_driver``, found through the ``rb2.adapters`` entry points
that already make a framework servable.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ag_ui.core import BaseEvent, CustomEvent, EventType, RunErrorEvent, RunFinishedEvent, RunStartedEvent
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .._brand import EVENT_NAMESPACE
from . import tools as _tools
from .events import event_to_wire, new_id
from .redaction import redact_value
from .registration import adapter_module, installed_frameworks
from .tool_declaration import UNSPECIFIED, ToolDeclaration
from .tool_schema import validate_declarations
from .tools import ToolAnnotations, ToolSpec, current_tool_call_id
from .turn_events import current_turn_events, emit_core_event
from .usage import record_llm_calls

logger = logging.getLogger(__name__)

#: The CUSTOM event every sub-agent event travels in.
SUBAGENT_EVENT = f"{EVENT_NAMESPACE}.subagent"

#: A sub-agent's name: its tool name too, and a path segment in the console's routes.
NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

#: The longest error message a failed sub-run puts on the wire.
_ERROR_MAX = 500

_JSON: TypeAdapter[Any] = TypeAdapter(Any)

_LIFECYCLE = frozenset({EventType.RUN_STARTED, EventType.RUN_FINISHED, EventType.RUN_ERROR})


def _now_ms() -> int:
    """AG-UI's own ``timestamp``: epoch milliseconds. Stamped on a sub-run's lifecycle events, so the
    run's duration can be read back from the event log, whose rows all carry their turn's write
    time."""
    return time.time_ns() // 1_000_000


# --- the driver seam ----------------------------------------------------------------------------


@dataclass
class SubagentOutcome:
    """What a driver yields last: the run's structured output and the model calls it made.

    ``llm_calls`` are ``llm_calls`` row dicts (``rb2.record_llm_calls``); a row without a
    ``purpose`` or ``agent_id`` is stamped ``"subagent"`` and the sub-agent's name.
    """

    output: Any
    llm_calls: list[dict[str, Any]] = field(default_factory=list)


@runtime_checkable
class SubagentDriver(Protocol):
    """Runs one SDK's agent as a sub-agent. An adapter module exposes one as ``subagent_driver``."""

    #: The framework id, as the ``rb2.adapters`` entry point names it.
    framework: str

    def accepts(self, agent: Any) -> bool:
        """Whether ``agent`` is an agent object of this driver's SDK."""
        ...

    def output_type(self, agent: Any) -> Any:
        """The Python type of ``agent``'s output (for its schema), or ``rb2.UNSPECIFIED``."""
        ...

    def stream(self, agent: Any, prompt: str, *, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        """Run ``agent`` on ``prompt``: its AG-UI events as they happen, then one :class:`SubagentOutcome`.

        The run's own lifecycle (``RUN_STARTED`` / ``RUN_FINISHED`` / ``RUN_ERROR``) is core's and is
        dropped if yielded. A failed run raises; closing the iterator must tear the run down.
        """
        ...


@runtime_checkable
class TypedSubagentDriver(SubagentDriver, Protocol):
    """Optional driver support for SDKs that consume validated models directly."""

    def stream_input(
        self, agent: Any, value: BaseModel, *, name: str
    ) -> AsyncIterator[BaseEvent | SubagentOutcome] | None:
        """Return the run's stream, or None to request the usual rendered prompt.

        Core calls this only when the application supplied no custom prompt.
        """
        ...


def driver_for(agent: Any, framework: str | None = None) -> SubagentDriver:
    """The installed driver that runs ``agent``: the named framework's, else the first that accepts it."""
    if framework is not None:
        driver = getattr(adapter_module(framework), "subagent_driver", None)
        if driver is None:
            raise ValueError(f"the {framework!r} adapter cannot run sub-agents (it has no subagent_driver)")
        if not driver.accepts(agent):
            raise TypeError(f"the {framework!r} adapter cannot run a {type(agent).__name__} as a sub-agent")
        return driver
    frameworks = installed_frameworks()
    for candidate in frameworks:
        try:
            driver = getattr(adapter_module(candidate), "subagent_driver", None)
        except Exception:  # an adapter whose SDK is broken here cannot be the one wanted
            logger.debug("adapter %s could not be loaded to look for a sub-agent driver", candidate, exc_info=True)
            continue
        if driver is not None and driver.accepts(agent):
            return driver
    raise TypeError(
        f"no installed adapter runs a {type(agent).__name__} as a sub-agent "
        f"(installed frameworks: {', '.join(frameworks) or 'none'}); pass driver= to supply one"
    )


# --- where a sub-run's events go ----------------------------------------------------------------

#: Delivers an event one level up: into the enclosing sub-run's stream, a console capture, or the turn.
_deliver: contextvars.ContextVar[Callable[[CustomEvent], None] | None] = contextvars.ContextVar(
    "ragbits_subagent_deliver", default=None
)
#: The sub-run the running code belongs to, for a nested sub-run's ``parentRunId``.
_current_run: contextvars.ContextVar[str | None] = contextvars.ContextVar("ragbits_subagent_run", default=None)


def _deliver_to_turn(envelope: CustomEvent) -> None:
    if not emit_core_event(envelope):
        logger.debug("a sub-agent event outside a served turn was not streamed")


@contextlib.contextmanager
def forward_subagent_events(sink: Callable[[dict[str, Any]], None]) -> Iterator[None]:
    """Hand the inner events of the sub-runs started inside, unwrapped, to ``sink`` instead of the turn.

    For running a sub-agent where there is no turn to stream to — the console. ``sink`` is called
    synchronously, in order, from wherever the sub-run emits (a sync tool's worker thread included),
    and must not block. A nested sub-run's events stay wrapped inside its parent's stream, exactly as
    a turn would carry them. A task started inside inherits the forwarding.
    """
    token = _deliver.set(lambda envelope: sink(envelope.value["event"]))
    try:
        yield
    finally:
        _deliver.reset(token)


@contextlib.contextmanager
def capture_subagent_events() -> Iterator[list[dict[str, Any]]]:
    """Collect the inner events of the sub-runs started inside, unwrapped, instead of streaming them."""
    events: list[dict[str, Any]] = []
    with forward_subagent_events(events.append):
        yield events


# --- the declaration ----------------------------------------------------------------------------


class SubagentTask(BaseModel):
    """The input of a sub-agent declared without an ``input_type``: one task, in words."""

    model_config = ConfigDict(extra="forbid")

    task: str = Field(
        description="What the sub-agent should do, in full: it sees nothing of the conversation but this."
    )


@dataclass(frozen=True)
class SubagentDeclaration:
    """A declared sub-agent: an SDK agent, its driver and its typed contract. Made by :func:`declare_subagent`."""

    agent: Any
    driver: SubagentDriver
    name: str
    description: str
    label: str | None
    #: Validates a call's input; named ``{name}Input`` and closed (``extra="forbid"``).
    input_model: type[BaseModel]
    #: The output's JSON schema, or ``None`` when the agent's output type is not declared.
    output_schema: dict[str, Any] | None
    prompt: Callable[[Any], str] | None = None

    @property
    def framework(self) -> str:
        return self.driver.framework

    def validate_input(self, input: Any = None, /, **fields: Any) -> BaseModel:
        """A call's input as the input model: a model, a mapping, keywords, or a task string."""
        if isinstance(input, BaseModel):
            # The declaration closes a subclass of the application's model for JSON
            # callers. An instance of the declared type has already run its validators.
            if (
                not fields
                and not input.model_extra
                and (
                    isinstance(input, self.input_model)
                    or type(input) is getattr(self.input_model, "__rb2_input_type__", None)
                )
            ):
                return input
            values = input.model_dump(exclude_computed_fields=True)
            for key, field_info in self.input_model.model_fields.items():
                alias = field_info.validation_alias
                if isinstance(alias, str) and alias in fields:
                    values.pop(key, None)
            return self.input_model.model_validate({**values, **fields}, by_name=True)
        if isinstance(input, str):
            if "task" not in self.input_model.model_fields:
                raise TypeError(f"sub-agent {self.name!r} takes {self.input_model.__name__}, not a task string")
            return self.input_model.model_validate({"task": input, **fields}, by_name=True)
        if isinstance(input, Mapping):
            return self.input_model.model_validate({**input, **fields})
        if input is None:
            return self.input_model.model_validate(fields)
        raise TypeError(f"sub-agent {self.name!r} cannot take a {type(input).__name__} as its input")

    def render_prompt(self, value: BaseModel) -> str:
        """The prompt the SDK agent is run on: the task itself, the application's rendering, or the input as JSON."""
        if self.prompt is not None:
            return self.prompt(value)
        if isinstance(value, SubagentTask):
            return value.task
        return value.model_dump_json(indent=2)

    async def run(self, input: Any = None, /, **fields: Any) -> Any:
        """Run the sub-agent and return its structured output.

        Inside a served turn its run streams into the turn as it happens, and its model calls bill
        the turn. Outside one it simply runs. A failed run raises what the SDK raised, after
        streaming a ``RUN_ERROR``; a cancelled one is torn down with its caller.
        """
        return await _run(self, self.validate_input(input, **fields))

    def tool_declaration(self) -> ToolDeclaration:
        """The sub-agent as a tool's contract: its name, description, input and output schemas."""
        return ToolDeclaration(
            name=self.name,
            method_name=self.name,
            description=self.description,
            parameters=self.input_model.model_json_schema(),
            output_schema=self.output_schema,
            input_model=self.input_model,
            annotations=ToolAnnotations(title=self.label),
        )

    def tool_spec(self) -> ToolSpec:
        """The sub-agent as a bound ``ToolSpec`` any adapter renders: it answers with its output as JSON.

        Guarded like any tool: a failed sub-run is a tool failure the calling model is told about,
        not a failed turn. Which call delegated is not this SDK-agnostic form's to know: the adapter
        edge that renders it sets ``tool_call_scope`` around the handler, and the sub-run names
        that call.
        """

        async def delegate(value: BaseModel) -> Any:
            output = await _run(self, value)
            return _JSON.dump_python(output, mode="json", fallback=repr)

        return self.tool_declaration()._bind_validated(delegate)

    def wire(self) -> dict[str, Any]:
        """The sub-agent as the console lists it."""
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "framework": self.framework,
            "input_schema": self.input_model.model_json_schema(),
            "output_schema": self.output_schema,
        }


def declare_subagent(
    agent: Any,
    *,
    name: str,
    description: str,
    label: str | None = None,
    input_type: type[BaseModel] | None = None,
    prompt: Callable[[Any], str] | None = None,
    framework: str | None = None,
    driver: SubagentDriver | None = None,
) -> SubagentDeclaration:
    """Declare ``agent`` — an SDK agent object — as a sub-agent another agent can call.

    ``name`` is its id, its tool name and its console path segment (``[A-Za-z0-9_-]{1,64}``);
    ``description`` is what a calling model reads to decide when to delegate. ``input_type`` is a
    Pydantic model of what it takes (default: one ``task`` string); the SDK agent is run on
    ``prompt(input)``, else on the task string or the input as JSON. Its output schema is derived from
    the SDK agent's own output type.

    ``framework`` picks the adapter whose driver runs it (default: the first installed one that
    accepts ``agent``); ``driver`` supplies one directly, for an SDK no adapter covers.

    Refuses, at declaration, a name the console could not route and an input schema some adapter
    could not offer a model.
    """
    if not NAME_RE.fullmatch(name):
        raise ValueError(f"invalid sub-agent name {name!r}: use [A-Za-z0-9_-]{{1,64}}")
    resolved = driver if driver is not None else driver_for(agent, framework)
    base = input_type if input_type is not None else SubagentTask
    if not (isinstance(base, type) and issubclass(base, BaseModel)):
        raise TypeError(f"sub-agent {name!r}: input_type must be a Pydantic model class")
    # Named `{name}Input` because that is how a tool's argument errors are told apart from its own
    # (`rb2.core.tools.guarded`), and closed because every adapter's schema gate wants it.
    input_model = type(
        f"{name}Input",
        (base,),
        {
            "model_config": ConfigDict(**{**base.model_config, "extra": "forbid"}),
            "__module__": base.__module__,
            "__rb2_input_type__": input_type,
        },
    )
    output_type = resolved.output_type(agent)
    output_schema = None if output_type is UNSPECIFIED else TypeAdapter(output_type).json_schema(mode="serialization")
    declaration = SubagentDeclaration(
        agent=agent,
        driver=resolved,
        name=name,
        description=description,
        label=label,
        input_model=input_model,
        output_schema=output_schema,
        prompt=prompt,
    )
    problems = validate_declarations([declaration.tool_declaration()])
    if problems:
        raise ValueError(f"sub-agent {name!r} cannot be offered as a tool on every adapter: " + "; ".join(problems))
    return declaration


# --- one run ------------------------------------------------------------------------------------


def _error_text(exc: BaseException) -> str:
    message, _ = redact_value(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
    return message if len(message) <= _ERROR_MAX else message[: _ERROR_MAX - 1] + "…"


async def _run(declaration: SubagentDeclaration, value: BaseModel) -> Any:
    run_id = new_id()
    outbox = current_turn_events()
    thread_id = outbox.thread_id if outbox is not None else ""
    parent_run_id = _current_run.get() or (outbox.run_id if outbox is not None else None) or None
    up = _deliver.get() or _deliver_to_turn

    def emit(inner: BaseEvent, **start: Any) -> None:
        up(
            CustomEvent(
                name=SUBAGENT_EVENT,
                value={"runId": run_id, "name": declaration.name, **start, "event": event_to_wire(inner)},
            )
        )

    emit(
        RunStartedEvent(thread_id=thread_id, run_id=run_id, parent_run_id=parent_run_id, timestamp=_now_ms()),
        label=declaration.label,
        framework=declaration.framework,
        parentToolCallId=current_tool_call_id(),
        input=value.model_dump(mode="json"),
    )
    # Inside the run, a nested sub-agent delivers into this run's stream, names this run as its
    # parent, and is called by none of the *outer* agent's tool calls.
    deliver_token = _deliver.set(emit)
    run_token = _current_run.set(run_id)
    call_token = _tools._tool_call_id.set(None)
    try:
        outcome: SubagentOutcome | None = None
        driver = declaration.driver
        stream = None
        if declaration.prompt is None and isinstance(driver, TypedSubagentDriver):
            stream = driver.stream_input(declaration.agent, value, name=declaration.name)
        if stream is None:
            stream = driver.stream(declaration.agent, declaration.render_prompt(value), name=declaration.name)
        try:
            async for item in stream:
                if isinstance(item, SubagentOutcome):
                    outcome = item
                elif item.type not in _LIFECYCLE:
                    emit(item)
        finally:
            closing = getattr(stream, "aclose", None)
            if closing is not None:
                await closing()
        if outcome is None:
            raise RuntimeError(
                f"the {declaration.framework} driver ended sub-agent {declaration.name!r} without an output"
            )
    except Exception as exc:
        logger.warning("sub-agent %s failed", declaration.name, exc_info=exc)
        emit(RunErrorEvent(message=_error_text(exc), timestamp=_now_ms()))
        raise
    finally:
        _tools._tool_call_id.reset(call_token)
        _current_run.reset(run_token)
        _deliver.reset(deliver_token)
    record_llm_calls(
        [
            {**row, "purpose": row.get("purpose") or "subagent", "agent_id": row.get("agent_id") or declaration.name}
            for row in outcome.llm_calls
        ]
    )
    emit(
        RunFinishedEvent(
            thread_id=thread_id,
            run_id=run_id,
            result=_JSON.dump_python(outcome.output, mode="json", fallback=repr),
            timestamp=_now_ms(),
        )
    )
    return outcome.output


__all__ = [
    "NAME_RE",
    "SUBAGENT_EVENT",
    "SubagentDeclaration",
    "SubagentDriver",
    "SubagentOutcome",
    "SubagentTask",
    "TypedSubagentDriver",
    "capture_subagent_events",
    "declare_subagent",
    "forward_subagent_events",
    "driver_for",
]
