"""Let each person choose the model that answers them.

The settings extension shows the form and stores each person's answer. with_choice() applies it to one
turn. server.py has to call it: see https://ragbits.dev/recipe-choose-model.html.
"""

from __future__ import annotations

import copy
from typing import Any, Literal

from config import config
from pydantic import BaseModel, Field
from rb2.settings import settings

# What people see, and the model behind it. None is the project's own default, config.model.
# Write a model the way config.model does: "openai:gpt-4.1" for Pydantic AI, "gpt-4.1" for the
# OpenAI Agents SDK.
MODELS: dict[str, str | None] = {
    "Standard": None,
    "Fast": "openai:gpt-4.1-nano",
    "Thorough": "openai:gpt-4.1",
}


class Choices(BaseModel):
    model: Literal["Standard", "Fast", "Thorough"] = Field("Standard", title="Model")  # the names in MODELS


def with_choice(agent: Any, chosen: dict[str, Any]) -> Any:
    """The agent for one turn: the same instructions and tools, on the model this person chose."""
    model = MODELS.get(chosen.get("model", ""))
    if model is None or config.model == "test":  # the offline demo has one model
        return agent
    picked = copy.copy(agent)  # turns run at the same time, so the shared agent must not change
    picked.model = model
    return picked


def setup(app: Any) -> None:
    app.configure([settings(form=Choices)])
