"""What an application registers, and the records the feature keeps about it.

A **workflow** is an operator-facing automation the application owns: a stable id, a title, a
configuration schema, an optional manual-run parameter schema and an executor. The feature owns
the contract around it — the catalogue, configuration, manual runs, run status and history — and
never what a run does.

Two executor shapes, told apart by what the object offers:

- an **inline executor** is an ``async`` callable taking a :class:`RunContext` and returning a
  :class:`RunResult`; the run request waits for it, so the response carries the finished run.
- a **background executor** has ``start(context) -> handle`` and ``status(handle) -> RunUpdate``;
  the run request answers ``202`` with a queued run, and the status route asks the adapter again
  until the run is terminal. The feature schedules nothing and holds no task: the adapter owns
  execution. Adding ``cancel(handle)`` is what makes a workflow advertise cancellation.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Generic, Literal, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

#: A workflow id is a path segment the launcher relays and a key an adapter stores: lower-case,
#: digits, ``-`` and ``_``, at most 64 characters.
WORKFLOW_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
#: New runs use ``uuid4().hex``; hyphenated UUIDs keep existing application history links valid.
RUN_ID_RE = re.compile(r"(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\Z")

RunStatus = Literal[
    "queued", "running", "pending", "success", "failed", "cancelled", "skipped", "approved", "rejected_by_user"
]
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"success", "failed", "cancelled", "skipped", "approved", "rejected_by_user"}
)

#: The marker the console reads to show a configuration property read-only (the key the existing
#: schema-driven console already honours).
ADMIN_EDITABLE = "admin_editable"

C = TypeVar("C", bound=BaseModel)
P = TypeVar("P", bound=BaseModel)


def fixed(default: Any, **kwargs: Any) -> Any:
    """A configuration field operators see but cannot change: the console shows it read-only and a
    save never stores it, so the registration's default is always what a run receives."""
    extra = dict(kwargs.pop("json_schema_extra", None) or {})
    extra[ADMIN_EDITABLE] = False
    return Field(default, json_schema_extra=extra, **kwargs)


class NoConfig(BaseModel):
    """The schema of a workflow with nothing to configure, and the parameters of a triggered run
    of a workflow that takes none."""

    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class RunContext(Generic[C, P]):
    """What an executor receives: validated configuration and parameters, never raw JSON."""

    workflow_id: str
    run_id: str
    config: C
    params: P
    trigger: str = "manual"


class RunResult(BaseModel):
    """An inline operation's outcome, including a proposal awaiting external approval.

    Pending proposals remain mutable in shared history until approved or rejected. Skipped and
    approval outcomes do not count as successful execution in the catalogue's health metrics.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["success", "failed", "pending", "skipped", "approved", "rejected_by_user"]
    summary: str = Field(default="", max_length=4_000)
    error: str | None = Field(default=None, max_length=4_000)
    output: dict[str, Any] | None = None


class RunUpdate(BaseModel):
    """What a background adapter reports about a run it started."""

    model_config = ConfigDict(extra="forbid")

    status: RunStatus
    summary: str = Field(default="", max_length=4_000)
    error: str | None = Field(default=None, max_length=4_000)
    output: dict[str, Any] | None = None


class WorkflowRun(BaseModel):
    """One run as the history adapter stores it. ``handle`` is the background adapter's own
    reference and is never served to the console."""

    id: str
    workflow_id: str
    trigger_source: str = "manual"
    status: RunStatus
    summary: str = ""
    error: str | None = None
    output: dict[str, Any] | None = None
    handle: str | None = None
    started_at: datetime
    finished_at: datetime | None = None

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


@dataclass
class StoredConfig:
    """A workflow's saved switch and configuration, as the config adapter stores it."""

    enabled: bool
    config: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class BackgroundExecutor(Protocol):
    """An adapter that runs workflows elsewhere and answers for them by handle."""

    async def start(self, context: RunContext[Any, Any]) -> str: ...

    async def status(self, handle: str) -> RunUpdate: ...


@runtime_checkable
class CancellableExecutor(BackgroundExecutor, Protocol):
    """A background adapter that can also stop a run. Only these advertise cancellation."""

    async def cancel(self, handle: str) -> None: ...


InlineExecutor = Callable[[RunContext[Any, Any]], Awaitable[RunResult]]
Execution = Literal["inline", "background"]


def execution_of(executor: object) -> Execution:
    if callable(getattr(executor, "start", None)) and callable(getattr(executor, "status", None)):
        return "background"
    call = executor if inspect.isroutine(executor) else getattr(executor, "__call__", None)  # noqa: B004
    if call is not None and inspect.iscoroutinefunction(call):
        return "inline"
    raise TypeError(
        "a workflow executor is an async callable returning RunResult, or an object with async "
        f"start(context) and status(handle); got {executor!r}"
    )


def cancellable(executor: object) -> bool:
    return execution_of(executor) == "background" and callable(getattr(executor, "cancel", None))


@dataclass(frozen=True)
class Workflow(Generic[C, P]):
    """One application workflow registration.

    ``params`` is the manual-run parameter schema; ``None`` means the workflow runs only from its
    own trigger and the console offers no Run button. ``triggers`` are display labels only — the
    feature schedules nothing. A workflow is off until an operator enables it unless
    ``enabled_by_default`` says otherwise.
    """

    id: str
    title: str
    executor: Any
    config: type[C] = NoConfig  # ty: ignore[invalid-assignment]
    params: type[P] | None = None
    description: str = ""
    triggers: tuple[str, ...] = ("manual",)
    production: bool = True
    enabled_by_default: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not WORKFLOW_ID_RE.fullmatch(self.id):
            raise ValueError(f"invalid workflow id {self.id!r}: expected {WORKFLOW_ID_RE.pattern}")
        if not self.title.strip():
            raise ValueError(f"workflow {self.id!r} needs a title")
        for label, schema in (("config", self.config), ("params", self.params)):
            if schema is not None and not (isinstance(schema, type) and issubclass(schema, BaseModel)):
                raise TypeError(f"workflow {self.id!r}: {label} must be a pydantic model class")
        execution_of(self.executor)
        object.__setattr__(self, "triggers", tuple(self.triggers))

    @property
    def execution(self) -> Execution:
        return execution_of(self.executor)

    @property
    def cancellable(self) -> bool:
        return cancellable(self.executor)

    def config_schema(self) -> dict[str, Any]:
        return self.config.model_json_schema()

    def params_schema(self) -> dict[str, Any] | None:
        return self.params.model_json_schema() if self.params is not None else None

    def fixed_fields(self) -> frozenset[str]:
        properties = self.config_schema().get("properties", {})
        return frozenset(name for name, prop in properties.items() if prop.get(ADMIN_EDITABLE) is False)
