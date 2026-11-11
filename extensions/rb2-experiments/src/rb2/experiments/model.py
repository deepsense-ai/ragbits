"""An experiment as an operator saves it: a base agent, weighted variants and the segment enrolled."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTRACT = "ragbits.experiments.v1"

VariantId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")]
AgentName = Annotated[str, Field(min_length=1, max_length=200)]
UserId = Annotated[str, Field(min_length=1, max_length=200)]
Path = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.-]+$")]
Scalar = str | int | float | bool | None
Status = Literal["draft", "running", "stopped"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Variant(Model):
    """One arm: the registered agent its users' new conversations are pinned to, and its share."""

    id: VariantId
    agent: AgentName
    weight: int = Field(default=50, ge=0, le=100)


class Segment(Model):
    """Who is enrolled. ``members`` are pinned to a variant; ``users`` are always enrolled; everyone
    else must match ``roles`` (any of) and ``user_properties`` (all of) when given — and when only a
    user list is given, nobody else is enrolled. ``traffic_percent`` then samples the rest."""

    users: list[UserId] = Field(default_factory=list, max_length=1000)
    members: dict[UserId, VariantId] = Field(default_factory=dict, max_length=1000)
    roles: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=50)
    user_properties: dict[Path, Scalar] = Field(default_factory=dict, max_length=20)
    traffic_percent: float = Field(default=100, ge=0, le=100)

    @model_validator(mode="after")
    def check(self):
        if any(isinstance(v, str) and len(v) > 500 for v in self.user_properties.values()):
            raise ValueError("User property values must be at most 500 characters")
        return self

    @property
    def has_criteria(self) -> bool:
        return bool(self.roles or self.user_properties)


class ExperimentInput(Model):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    #: The base agent: new conversations that would be served by it are split across the variants.
    agent: AgentName
    status: Status = "draft"
    variants: list[Variant] = Field(min_length=2, max_length=10)
    segment: Segment = Field(default_factory=Segment)

    @model_validator(mode="after")
    def check(self):
        if not self.name.strip():
            raise ValueError("Name must not be blank")
        ids = [variant.id for variant in self.variants]
        if len(set(ids)) != len(ids):
            raise ValueError("Variant ids must be unique")
        if sum(variant.weight for variant in self.variants) <= 0:
            raise ValueError("At least one variant needs a positive weight")
        if unknown := set(self.segment.members.values()) - set(ids):
            raise ValueError(f"Pinned members name unknown variants: {sorted(unknown)}")
        return self

    def variant(self, variant_id: str) -> Variant | None:
        return next((v for v in self.variants if v.id == variant_id), None)


class Experiment(ExperimentInput):
    id: str
    created_at: str
    updated_at: str
    started_at: str | None = None
