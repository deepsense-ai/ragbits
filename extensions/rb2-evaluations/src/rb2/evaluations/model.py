"""The saved definition and the metric seam for recorded-conversation evaluations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.-]+$")]
Text = Annotated[str, Field(min_length=1, max_length=500)]
Scalar = str | int | float | bool | None
CONTRACT = "ragbits.evaluations.v1"
TERMINAL = {"completed", "cancelled", "error"}


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Filters(Model):
    annotations: dict[Name, list[Text]] = Field(default_factory=dict, max_length=20)
    user_properties: dict[Name, Scalar] = Field(default_factory=dict, max_length=20)
    tools: list[Text] = Field(default_factory=list, max_length=30)
    user_id: str | None = Field(default=None, max_length=200)
    agent_id: str | None = Field(default=None, max_length=200)
    min_messages: int = Field(default=0, ge=0, le=20000)
    max_messages: int | None = Field(default=None, ge=0, le=20000)
    sample_percent: float = Field(default=100, ge=0, le=100)
    sample_seed: str = Field(default="default", min_length=1, max_length=128)
    max_conversations: int = Field(default=100, ge=1, le=1000)

    @model_validator(mode="after")
    def check(self):
        if self.max_messages is not None and self.max_messages < self.min_messages:
            raise ValueError("Maximum messages must be at least minimum messages")
        if any(not labels or len(labels) > 50 for labels in self.annotations.values()):
            raise ValueError("Each annotation needs 1-50 labels")
        if any(isinstance(v, str) and len(v) > 500 for v in self.user_properties.values()):
            raise ValueError("User property values must be at most 500 characters")
        return self


class MetricSpec(Model):
    id: Name
    metric: Name
    minimum: float | None = None
    maximum: float | None = None
    text: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def check(self):
        if self.minimum is not None and self.maximum is not None and self.maximum < self.minimum:
            raise ValueError("Maximum score must be at least minimum score")
        if self.metric == "assistant_contains" and not self.text.strip():
            raise ValueError("Assistant contains needs text")
        if self.metric != "assistant_contains" and self.text:
            raise ValueError("Text is only supported by assistant_contains")
        return self


class Definition(Model):
    name: str = Field(min_length=1, max_length=200)
    filters: Filters = Field(default_factory=Filters)
    metrics: list[MetricSpec] = Field(min_length=1, max_length=20)
    #: Also score live conversations after each turn, for Analytics (ADR 0271).
    online: bool = False

    @model_validator(mode="after")
    def check(self):
        if not self.name.strip():
            raise ValueError("Name must not be blank")
        if len({m.id for m in self.metrics}) != len(self.metrics):
            raise ValueError("Metric ids must be unique")
        return self


@dataclass(frozen=True)
class Message:
    role: str
    text: str


@dataclass(frozen=True)
class Conversation:
    """A bounded snapshot of visible messages and tool names; never SDK memory or user credentials."""

    tenant_id: str
    conversation_id: str
    messages: tuple[Message, ...]
    tools: tuple[str, ...]


class MetricError(Exception):
    """A measurement failure whose message is a bounded description safe to store and show.

    Any other exception a metric raises is stored as ``Metric raised <type>``; neither is ever a score.
    """


@dataclass(frozen=True)
class Metric:
    """An application-defined async measurement. Return a finite number; errors fail only this score.

    ``scale_min``/``scale_max`` declare the range the metric can return, when known: a value outside
    it is an error, and the analytics rows carry the range so scales are never pooled. ``judge`` is
    set by :func:`~rb2.evaluations.judge.llm_judge` and describes its server-side configuration.
    """

    id: str
    title: str
    measure: Callable[[Conversation], Awaitable[float]]
    version: str = "1"
    scale_min: float | None = None
    scale_max: float | None = None
    description: str = ""
    judge: Any = field(default=None, compare=False, repr=False)


class Start(Model):
    definition_id: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class Score(Model):
    metric_id: str
    value: float | None = None
    passed: bool | None = None
    error: str | None = None


Status = Literal["queued", "running", "completed", "cancelled", "error"]
