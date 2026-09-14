"""Explicit, side-effect-free test targets for the Simulations console example."""

from __future__ import annotations

from rb2.simulations import (
    PydanticSimulatedUser,
    ScriptedSimulatedUser,
    SimulationTarget,
    TargetReply,
    TargetRequest,
)

POLICY = (
    "You are a shop's customer-service assistant. Answer concisely using only this policy: "
    "Customers may return a purchase within 30 days. A receipt is required as proof of purchase. "
    "You cannot process a return or access customer accounts. Do not claim to perform actions."
)


async def policy_fixture(request: TargetRequest) -> TargetReply:
    """Offline target: a real callback, but deliberately not an LLM-quality benchmark."""
    message = request.message.casefold()
    if any(word in message for word in ("proof", "receipt", "provide")):
        answer = "Please provide your receipt as proof of purchase."
    elif any(word in message for word in ("return", "long", "purchase")):
        answer = "You can return your purchase within 30 days."
    else:
        answer = "I can explain the return window and required proof of purchase."
    # No model was called: these are known zeros, not missing usage measurements.
    return TargetReply(text=answer, input_tokens=0, output_tokens=0)


def registrations(model: str | None = None) -> list[SimulationTarget]:
    """The offline target is always available; an LLM target requires explicit model configuration."""
    targets = [
        SimulationTarget(
            id="policy-fixture",
            title="Return policy · offline fixture",
            description="Deterministic user and replies. No model calls, credentials, or external actions.",
            respond=policy_fixture,
            simulated_user=ScriptedSimulatedUser(),
        )
    ]
    if not model:
        return targets

    # Import and provider initialization happen only when the operator explicitly selects a model
    # at deployment time. Keys stay in the provider's environment, never in the console payload.
    from pydantic_ai import Agent

    target_agent = Agent(model, instructions=POLICY, model_settings={"max_tokens": 512}, retries=0)
    user_agent = Agent(model, model_settings={"max_tokens": 512}, retries=0)

    async def llm_policy(request: TargetRequest) -> TargetReply:
        result = await target_agent.run(
            request.message,
            message_history=request.state.get("messages", []),
        )
        request.state["messages"] = result.all_messages()
        usage = result.usage
        return TargetReply(
            text=result.output,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )

    targets.append(
        SimulationTarget(
            id="policy-llm",
            title="Return policy · LLM test agent",
            description="LLM user and assistant, isolated history, no tools. Runs incur provider charges.",
            respond=llm_policy,
            simulated_user=PydanticSimulatedUser(user_agent),
        )
    )
    return targets
