"""Simulated users: a deterministic scripted one, and an LLM-backed helper over an injected agent.

Both receive a :class:`~rb2.simulations.model.UserRequest`, which carries the persona, the
current goal and the transcript — and never a task's ``expected`` text.
"""

from __future__ import annotations

from typing import Any

from .model import UserRequest

DEFAULT_INSTRUCTIONS = (
    "You are role-playing a user talking to an assistant, to test it. Stay in character as the "
    "persona below. Write only the user's next message: no labels, no quotation marks, no "
    "commentary about the test. Pursue the current goal; if the assistant has not accomplished it "
    "yet, rephrase, clarify or follow up the way this persona would."
)


class ScriptedSimulatedUser:
    """A simulated user that needs no model: it sends the goal, then a fixed follow-up.

    The opening message of a task is the goal itself; each later message on the same task is
    ``follow_up`` formatted with ``goal``. Deterministic, free and offline — for tests, demos and
    smoke runs of a target.
    """

    def __init__(self, follow_up: str = "That did not answer it yet. Again: {goal}") -> None:
        self._follow_up = follow_up

    async def __call__(self, request: UserRequest) -> str:
        if request.task_turn == 0:
            return request.goal
        return self._follow_up.format(goal=request.goal)


def build_user_prompt(request: UserRequest, *, max_history_turns: int = 10, max_message_chars: int = 2_000) -> str:
    """The per-call prompt an LLM simulated user writes its next message from.

    Built from the persona, the current goal and the most recent ``max_history_turns`` of the
    transcript (each message clipped to ``max_message_chars``). There is no ``expected`` text in a
    :class:`UserRequest`, so none can reach the prompt.
    """
    lines = [
        "## Persona",
        request.persona,
        "",
        f"## Current goal (task {request.task_index + 1} of {request.task_count})",
        request.goal,
        "",
        "## Conversation so far",
    ]
    recent = request.history[-max_history_turns:] if max_history_turns > 0 else ()
    if len(request.history) > len(recent):
        lines.append(f"({len(request.history) - len(recent)} earlier turns omitted)")
    if not recent:
        lines.append("(none — write the opening message)")
    for exchange in recent:
        lines.append(f"User: {exchange.user[:max_message_chars]}")
        lines.append(f"Assistant: {exchange.assistant[:max_message_chars]}")
    lines += ["", "Write the user's next message."]
    return "\n".join(lines)


class PydanticSimulatedUser:
    """An LLM simulated user over an injected ``pydantic_ai.Agent``.

    The helper never imports ``pydantic_ai``: it calls ``await agent.run(prompt)`` and reads the
    result's ``output``, so any object with that shape works and ``pydantic_ai`` stays an optional
    dependency of the application that constructs the agent (``rb2-simulations[pydantic-ai]``).

    Each call sends a fresh prompt from :func:`build_user_prompt` and no message history, so one
    agent is safe to share across concurrent runs. Give the agent text output (the default); the
    reply is stripped, and a non-text or empty reply fails the run with ``error``.

    ``instructions`` are prepended to every prompt; pass ``instructions=""`` when the agent already
    carries its own system prompt.
    """

    def __init__(
        self,
        agent: Any,
        *,
        instructions: str = DEFAULT_INSTRUCTIONS,
        max_history_turns: int = 10,
        max_message_chars: int = 2_000,
    ) -> None:
        if not callable(getattr(agent, "run", None)):
            raise TypeError("PydanticSimulatedUser needs an agent with an async run(prompt) method")
        self._agent = agent
        self._instructions = instructions
        self._max_history_turns = max_history_turns
        self._max_message_chars = max_message_chars

    def prompt(self, request: UserRequest) -> str:
        body = build_user_prompt(
            request, max_history_turns=self._max_history_turns, max_message_chars=self._max_message_chars
        )
        return f"{self._instructions}\n\n{body}" if self._instructions else body

    async def __call__(self, request: UserRequest) -> str:
        result = await self._agent.run(self.prompt(request))
        output = getattr(result, "output", None)
        if not isinstance(output, str):
            raise TypeError("the simulated-user agent must produce text output")
        return output.strip()
