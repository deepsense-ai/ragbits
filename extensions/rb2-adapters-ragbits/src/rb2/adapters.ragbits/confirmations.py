"""Tool confirmation: ragbits v1's approval protocol ↔ AG-UI run interrupts.

v1 gates a tool behind a PRE_TOOL hook that returns ``decision="ask"``. ``HookManager`` then
computes a **deterministic** id — ``sha256(hook_name:tool_name:sorted_arguments)`` — and looks it up
in ``AgentRunContext.tool_confirmations`` (``ChatContext.tool_confirmations`` on the chat path), a
list of ``{"confirmation_id", "confirmed"}``. Found and confirmed → the call proceeds; found and
declined → it is denied with a fixed reason; absent → a ``ConfirmationRequest`` is yielded and the
turn ends with a text-only summary instead of the tool's result.

AG-UI already models exactly this: a run that ends needing an answer finishes with a
``RunFinishedInterruptOutcome``, and the client answers by addressing each interrupt in the next
run's ``resume`` array. The ragbits frontend implements that half already
(``ChatStore.respondToConfirmation``), so this module is the translation in between — nothing new
is invented on the wire.

**The rule that makes the round-trip work: an interrupted turn persists no memory.** v1 appends a
``ToolCallResult`` of "⏳ Awaiting user confirmation" to the run's history; storing that would make
the resume run believe the tool already answered, so it would never re-issue the call. Leaving the
conversation's memory at its pre-turn state means the resume run replays the same request, the
model produces the same tool call, the id hashes the same, and the hook now finds it approved.
:func:`unanswered_user_text` is the other half of that rule — see its docstring.

Known limitation, inherent to v1's id scheme: if the model picks *different* arguments on the
re-run, the id differs and the user is asked again.
"""

from __future__ import annotations

import contextvars
from collections.abc import Mapping, Sequence
from typing import Any

from ag_ui.core import Interrupt, RunAgentInput, RunFinishedEvent, RunFinishedInterruptOutcome
from ragbits.agents import AgentRunContext
from ragbits.agents.confirmation import ConfirmationRequest
from rb2.core.events import resume_approved

#: ``Interrupt.reason`` for a tool awaiting approval — the value the frontend's
#: ``ConfirmationInterruptMetadata`` contract is keyed on.
TOOL_CALL_REASON = "tool_call"

# The turn's approvals, published for a registered agent function to pick up via `run_context()`.
# A ContextVar rather than a sixth argument to the agent-function contract: that contract is core's
# and shared by every framework (`rb2.core.registration`), and confirmations are v1's own
# protocol. Same reason `emit_artifact` reaches tool code through one (`rb2.core.artifacts`).
# The default is an immutable empty tuple, not a list: a mutable ContextVar default is shared by
# every context that never set one, so a single in-place edit would leak across every turn.
_pending: contextvars.ContextVar[Sequence[dict[str, Any]]] = contextvars.ContextVar(
    "ragbits_tool_confirmations", default=()
)


def set_pending_confirmations(approvals: list[dict[str, Any]]) -> contextvars.Token:
    """Publish this turn's approvals; pass the token to :func:`reset_pending_confirmations`."""
    return _pending.set(approvals)


def reset_pending_confirmations(token: contextvars.Token) -> None:
    _pending.reset(token)


def run_context(**kwargs: Any) -> AgentRunContext:
    """The ``AgentRunContext`` for this turn, carrying any approvals the user just gave.

    Pass it from a registered agent function::

        handle = agent.run_streaming(user_input, context=run_context())

    Without it a confirmation can be raised but never answered: v1 reads approvals off the run
    context, so a function that builds its own bare ``AgentRunContext`` — or passes none — asks the
    same question on every turn. Outside a served turn it is simply an empty context, so the same
    agent code still runs standalone.
    """
    return AgentRunContext(tool_confirmations=list(_pending.get()), **kwargs)


def confirmations_from_resume(run_input: RunAgentInput) -> list[dict[str, Any]]:
    """The ``resume`` entries of this run as v1's ``tool_confirmations`` list.

    A ``cancelled`` entry, and a ``resolved`` one whose payload does not say ``approved``, both
    read as a **decline** rather than as "no answer": the user was asked and responded, and
    treating that as absence would re-raise the same confirmation forever. A payload that is not
    a dict at all (``"yes"``, ``[1]`` — the wire type is open) reads the same way: it does not
    say ``approved``, and raising on it here would kill the turn mid-stream, after RUN_STARTED,
    instead of denying the tool with a reason the user can see.
    """
    return [
        {"confirmation_id": entry.interrupt_id, "confirmed": resume_approved(entry)} for entry in run_input.resume or []
    ]


def interrupt_outcome(
    requests: list[ConfirmationRequest], tool_call_ids: Mapping[str, str] | None = None
) -> RunFinishedInterruptOutcome | None:
    """The run outcome carrying ``requests``, or ``None`` when the turn needs no answer.

    ``metadata`` is the frontend's ``ConfirmationInterruptMetadata`` shape verbatim
    (``channels/web/packages/agui/src/events.ts``), so the approval card renders without a translation
    layer on the client.
    """
    if not requests:
        return None
    return RunFinishedInterruptOutcome(
        interrupts=[
            Interrupt(
                id=request.confirmation_id,
                tool_call_id=(tool_call_ids or {}).get(request.confirmation_id),
                reason=TOOL_CALL_REASON,
                message=request.tool_description,
                metadata={
                    "tool_name": request.tool_name,
                    "tool_description": request.tool_description,
                    "arguments": request.arguments,
                },
            )
            for request in requests
        ]
    )


def run_finished(
    run_input: RunAgentInput, requests: list[ConfirmationRequest], tool_call_ids: Mapping[str, str] | None = None
) -> RunFinishedEvent:
    """The turn's terminal event — an interrupt outcome when something is awaiting approval.

    ``tool_call_ids`` names the call each confirmation holds (by confirmation id), so the chat shows
    that call as waiting for approval.
    """
    return RunFinishedEvent(
        thread_id=run_input.thread_id,
        run_id=run_input.run_id,
        outcome=interrupt_outcome(requests, tool_call_ids),
    )


def unanswered_user_text(run_input: RunAgentInput) -> str:
    """The question a resume run is still answering, read off the frontend's replayed messages.

    ``last_user_message`` deliberately returns ``None`` on a resume (ADR 0005): for every other
    adapter the interrupted turn's work is already in stored memory, so re-reading the trailing
    user message would duplicate it. Here it is the opposite — the interrupted turn stored **no**
    memory (see the module docstring), so that message is not in the agent's history at all and the
    replay is the only place it survives.

    **The search walks backwards, it does not look only at the tail.** An interrupted turn ends with
    the assistant's text-only summary (v1 generates one instead of the tool's result), and the
    client replays the whole conversation — ``ChatStore.startRun`` sends
    ``messagesOfConversation(conversation)`` verbatim — so the trailing entry on a resume is that
    assistant message, never the user's question. Reading only the tail therefore yielded ``""``,
    and since the interrupted turn also stored no memory the resume run had neither input nor
    history: the model answered "your message didn't come through" and the approved tool was never
    re-issued. Reproduced end-to-end in the browser; the unit tests missed it only because their
    fixtures put the user message last.

    Returns ``""`` when the replay holds no user message at all, which is the honest input for a
    re-run: the confirmations still apply, the model just gets no fresh instruction.
    """
    for message in reversed(run_input.messages or []):
        if getattr(message, "role", None) != "user":
            continue
        content = getattr(message, "content", None)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(text for part in content if (text := getattr(part, "text", None)))
        return ""
    return ""
