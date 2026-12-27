"""Evaluate this agent from end to end: simulated users before a release, scores and ratings after it.

- Simulations play the scenarios in evaluate_agent_data/scenarios.json against this project's own agent.
- Evaluations score recorded conversations with an LLM judge and a rule in code.
- Feedback (extensions/feedback.py) collects what people thought of the answers.
- Analytics shows the three together.

Operators start runs on the console's pages. `main()` plays every scenario from the command line.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import rb2
from config import config
from pydantic_ai import Agent
from rb2.analytics import InsightsLayout, analytics
from rb2.evaluations import Conversation, Metric, evaluations, llm_judge
from rb2.simulations import (
    MemorySimulationStore,
    PydanticSimulatedUser,
    RunRequest,
    ScriptedSimulatedUser,
    SimulationService,
    SimulationTarget,
    TargetReply,
    TargetRequest,
    simulations,
)
from rb2.testing import TestClient

SCENARIOS = Path(__file__).with_name("evaluate_agent_data") / "scenarios.json"
MAX_TURNS = 8  # for a whole scenario; a run that needs more has failed

MODEL = "openai:gpt-4.1-mini"  # writes the simulated user's messages and judges conversations
# Raise it whenever the rubric or the model changes: scores of different versions are never averaged.
JUDGE_VERSION = "1"
RUBRIC = """\
How well did the assistant handle what the user asked for?
5: Everything asked for is answered, directly and without contradicting itself.
4: Answered, with a minor gap or some padding.
3: Partly answered, or the user had to ask again.
2: Mostly unhelpful, or an important part is missing.
1: Not answered, or it contradicts what the user or a tool said.
Saying honestly that something is not known is better than a confident guess.
Do not reward length or a friendly tone.
"""


async def words_per_answer(conversation: Conversation) -> float:
    """A rule in code: free, instant, and the same every time."""
    answers = [message.text for message in conversation.messages if message.role == "assistant"]
    return sum(len(answer.split()) for answer in answers) / max(len(answers), 1)


METRICS = [
    llm_judge(
        "helpful",
        "Helpfulness, 1 to 5",
        rubric=RUBRIC,
        model=MODEL,
        version=JUDGE_VERSION,
        api_key=lambda: config.secrets.openai_api_key,  # without it the judge is shown as not ready
    ),
    Metric("words_per_answer", "Words per answer", words_per_answer),
]

LAYOUT = InsightsLayout(
    title="Answer quality",
    panels=[
        "simulations.runs/outcomes-per-target",
        "evaluations.scores/pass-rate",
        "feedback.conversation_ratings/rating-distribution",
    ],
)

_client: TestClient | None = None


async def _ask_this_agent(request: TargetRequest) -> TargetReply:
    """The agent under test: this project's own, with its tools, on a temporary database."""
    if _client is None:
        raise RuntimeError("the simulation target is not running yet")
    reply = await _client.send(request.message, conversation_id=request.conversation_id)
    reply.raise_for_error()
    calls = [event.tool_call_name for event in reply.events if event.type == "TOOL_CALL_START"]
    return TargetReply(text=reply.text, tool_calls=calls)


def _target() -> SimulationTarget:
    """With an OpenAI key a model plays the user. Without one the user repeats the task's goal."""
    if config.secrets.openai_api_key:
        user: Any = PydanticSimulatedUser(Agent(MODEL, defer_model_check=True))
    else:
        user = ScriptedSimulatedUser()
    return SimulationTarget(
        id="this-agent",
        title="This project's agent",
        description="The agent as configured now. Its tools really run, so mind the ones that change something.",
        respond=_ask_this_agent,
        simulated_user=user,
    )


def setup(app: Any) -> None:
    async def keep_target_open(task: rb2.TaskContext) -> None:
        """Simulated conversations go to a database of their own, deleted when the server stops."""
        global _client
        async with TestClient(app, user_id="simulated-user", timeout=50) as _client:
            task.ready()
            await asyncio.Event().wait()

    app.configure([analytics(insights=LAYOUT), evaluations(*METRICS), simulations(_target())])
    app.background("evaluation_target", keep_target_open)


async def play_scenarios(app: Any) -> bool:
    """Play every scenario once and print the outcome. True when all of them passed."""
    global _client
    passed = True
    async with TestClient(app, user_id="simulated-user", timeout=50) as _client:
        service = SimulationService([_target()], simulated_user=None, store=MemorySimulationStore())
        await service.start()
        try:
            for scenario in json.loads(SCENARIOS.read_text(encoding="utf-8")):
                request = RunRequest(target_id="this-agent", scenario=scenario, max_turns=MAX_TURNS)
                run = await service.submit(request)
                while run.status in ("queued", "running"):
                    await asyncio.sleep(0.1)
                    run = await service.get(run.id)
                passed = passed and run.status == "passed"
                print(f"{run.status}: {scenario['name']}" + (f" ({run.error})" if run.error else ""))
        finally:
            await service.stop()
    return passed


def main() -> None:
    from server import app  # here, because server.py imports this file

    sys.exit(0 if asyncio.run(play_scenarios(app)) else 1)
