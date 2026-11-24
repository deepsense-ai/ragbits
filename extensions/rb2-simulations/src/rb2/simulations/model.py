"""The simulation vocabulary: the wire records, the bounds on them, and what callbacks receive.

A **scenario** is a named **persona** with an ordered list of **tasks**. Each task has a ``goal``
(what the simulated user tries to get done) and an ``expected`` text (what the check looks for in
the target's reply). A **run** plays one scenario against one registered **target**: a simulated
user writes a message for the current task, the target answers, the **check** decides whether the
task is done, and the run moves to the next task — until every task passed (``passed``) or the turn
budget ran out (``failed``). Every exchange is a **turn** in the run's transcript.

What each party sees is deliberately narrow. The simulated user receives the persona, the current
goal and the transcript; the target receives only the conversation. **Neither ever receives a
task's ``expected`` text** — only the check does — so a run cannot pass by the answer being
dictated to the agent under test.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

logger = logging.getLogger("rb2.simulations")

#: The wire contract version the base route serves.
CONTRACT = "ragbits.simulations.v1"

#: Contract bounds. ``MAX_TURNS`` is part of the wire contract; the rest bound what one request or
#: one run may make the server hold.
MAX_TURNS = 30
MAX_TASKS = 10
NAME_MAX = 120
PERSONA_MAX = 4_000
GOAL_MAX = 2_000
EXPECTED_MAX = 500
#: One simulated-user message or one target reply, as recorded in a turn.
TEXT_MAX = 8_000
TOOL_CALLS_MAX = 50
TOOL_NAME_MAX = 128
#: A ``POST /runs`` body larger than this is refused before it is parsed.
BODY_MAX = 64_000
ERROR_MAX = 500

#: A target id is a stable registration key: lower-case, digits, ``-`` and ``_``, at most 64.
TARGET_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
#: Run ids are minted by the service (``uuid4().hex``); anything else cannot name a run.
RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")

RunStatus = Literal["queued", "running", "passed", "failed", "cancelled", "error"]
TERMINAL_STATUSES: frozenset[str] = frozenset({"passed", "failed", "cancelled", "error"})
#: How a run ended, as the console and the ``simulations.runs`` dataset name it (``ragbits.insights.v1``):
#: ``turn_limit`` is a run stored ``failed`` — its turn budget ran out before every task passed — so a
#: run out of turns is never confused with one that errored; ``in_progress`` is queued or running.
RunOutcome = Literal["in_progress", "passed", "turn_limit", "cancelled", "error"]
_OUTCOMES: dict[str, RunOutcome] = {
    "queued": "in_progress",
    "running": "in_progress",
    "passed": "passed",
    "failed": "turn_limit",
    "cancelled": "cancelled",
    "error": "error",
}


def outcome_of(status: str) -> RunOutcome:
    """The outcome a stored status reads as; an unknown status reads as ``error``, never a pass."""
    return _OUTCOMES.get(status, "error")


_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_MAX)]
_Persona = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=PERSONA_MAX)]
_Goal = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=GOAL_MAX)]
_Expected = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=EXPECTED_MAX)]


# --- wire records ----------------------------------------------------------------------------------


class SimulationTask(BaseModel):
    """One step of a scenario. ``expected`` is required and never blank: a task with nothing to
    check cannot pass by default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    goal: _Goal
    expected: _Expected


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: _Name
    persona: _Persona
    tasks: list[SimulationTask] = Field(min_length=1, max_length=MAX_TASKS)

    def digest(self) -> str:
        """The scenario snapshot's version: ``sha256:`` and the first 12 hex digits of the SHA-256 of
        its canonical JSON. Two runs with the same digest executed the same persona and tasks."""
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()[:12]


class RunRequest(BaseModel):
    """The ``POST /runs`` body.

    ``rerun_of`` names a recorded run this one repeats: the body must then carry that run's target,
    scenario and turn budget unchanged (a changed scenario is a new run, not a rerun), and the new
    run records the link.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_id: str = Field(max_length=64)
    scenario: Scenario
    max_turns: int = Field(ge=1, le=MAX_TURNS, strict=True)
    rerun_of: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(max_length=TOOL_NAME_MAX)


class Turn(BaseModel):
    """One exchange: the simulated user's message, the target's reply, and what the check said."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    index: int = Field(ge=0)
    task_index: int = Field(ge=0)
    user: str = Field(max_length=TEXT_MAX)
    assistant: str = Field(max_length=TEXT_MAX)
    passed: bool
    latency_ms: int = Field(ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    tool_calls: list[ToolCall] = Field(default_factory=list, max_length=TOOL_CALLS_MAX)


class SimulationRun(BaseModel):
    """One run as stored and served. ``turns`` is the transcript so far — a cancelled, failed or
    errored run keeps every turn that completed before it stopped."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    target_id: str
    scenario: Scenario
    max_turns: int
    status: RunStatus
    created_at: datetime
    finished_at: datetime | None = None
    turns: list[Turn] = Field(default_factory=list)
    error: str | None = Field(default=None, max_length=ERROR_MAX)
    #: The recorded run this one repeats, when it was started as a rerun.
    rerun_of: str | None = None

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def outcome(self) -> RunOutcome:
        return outcome_of(self.status)

    @property
    def scenario_version(self) -> str:
        return self.scenario.digest()

    def wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target_id": self.target_id,
            "scenario": self.scenario.model_dump(mode="json"),
            "max_turns": self.max_turns,
            "status": self.status,
            "created_at": self.created_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "turns": [turn.model_dump(mode="json") for turn in self.turns],
            "error": self.error,
            "outcome": self.outcome,
            "scenario_version": self.scenario_version,
            "rerun_of": self.rerun_of,
        }


# --- what callbacks receive ------------------------------------------------------------------------


@dataclass(frozen=True)
class Exchange:
    """One completed turn of the conversation, as callbacks see it."""

    user: str
    assistant: str


@dataclass(frozen=True)
class UserRequest:
    """What the simulated user is asked to write the next message from.

    There is no ``expected`` here, by construction: the simulated user plays a person with a goal,
    not an examiner holding the answer.
    """

    run_id: str
    persona: str
    goal: str
    task_index: int
    task_count: int
    #: The run-wide turn index the next message will have.
    turn_index: int
    #: Turns already spent on the current task (0 for its opening message).
    task_turn: int
    history: tuple[Exchange, ...]
    #: Per-run scratch space for the simulated user, discarded when the run ends.
    state: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TargetRequest:
    """What the target is asked to answer: the new message and the conversation before it.

    No scenario, persona, goal or expected text — the agent under test sees a conversation only.
    ``conversation_id`` is fresh for every run, and ``state`` is a per-run dict the target may use
    to keep its own session (an SDK thread, a conversation handle) isolated from every other run.
    """

    run_id: str
    conversation_id: str
    turn_index: int
    message: str
    history: tuple[Exchange, ...]
    state: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TargetReply:
    """What a target answers. A target may also return a plain ``str``."""

    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    #: Names of the tools the target called while answering.
    tool_calls: Sequence[str] = ()


#: ``async (TargetRequest) -> TargetReply | str`` — the agent under test.
TargetCallback = Callable[[TargetRequest], Awaitable[TargetReply | str]]
#: ``async (UserRequest) -> str`` — writes the simulated user's next message.
SimulatedUser = Callable[[UserRequest], Awaitable[str]]
#: ``(task, reply_text) -> bool`` — decides whether ``reply_text`` completes ``task``. Synchronous
#: and deterministic by contract: it runs on the event loop for every turn.
Checker = Callable[[SimulationTask, str], bool]


@dataclass(frozen=True)
class SimulationTarget:
    """One explicitly registered target a run may be pointed at.

    Registering a target is the only way one becomes runnable: the feature discovers nothing and
    wraps no production adapter on its own. ``simulated_user`` overrides the extension-wide one for
    runs against this target.
    """

    id: str
    title: str
    respond: TargetCallback
    description: str = ""
    simulated_user: SimulatedUser | None = None
    #: An optional readiness probe, ``() -> str | None``: ``None`` when the target can run now, else
    #: the operator-facing reason it cannot (``"SUPPORT_STAGING_URL is not set"``). Asked when the
    #: console describes the targets and again before a run is accepted; it must be synchronous,
    #: fast and side-effect free, and never return a secret.
    readiness: Callable[[], str | None] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not TARGET_ID_RE.fullmatch(self.id):
            raise ValueError(f"invalid simulation target id {self.id!r}: expected {TARGET_ID_RE.pattern}")
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError(f"simulation target {self.id!r} needs a title")
        if not callable(self.respond):
            raise TypeError(f"simulation target {self.id!r}: respond must be an async callable")
        if self.simulated_user is not None and not callable(self.simulated_user):
            raise TypeError(f"simulation target {self.id!r}: simulated_user must be an async callable")
        if self.readiness is not None and not callable(self.readiness):
            raise TypeError(f"simulation target {self.id!r}: readiness must be a callable () -> str | None")

    def unavailable(self) -> str | None:
        """Why this target cannot run right now, or ``None`` when it can. A probe that raises or
        answers something other than ``None`` or a string reads as unavailable, with a fixed reason."""
        if self.readiness is None:
            return None
        try:
            reason = self.readiness()
        except Exception:
            logger.warning("simulation target %s readiness probe raised", self.id, exc_info=True)
            return "The target's readiness check failed"
        if reason is None:
            return None
        if not isinstance(reason, str) or not reason.strip():
            return "The target reported itself unavailable"
        return reason.strip()[:ERROR_MAX]

    def wire(self) -> dict[str, Any]:
        reason = self.unavailable()
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "available": reason is None,
            "detail": reason,
        }
