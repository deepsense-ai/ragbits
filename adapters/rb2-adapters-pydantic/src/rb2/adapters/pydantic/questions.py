"""``ask_user``: the agent asks the user a few questions on a form, and the run waits for the answers.

The model calls ``ask_user`` with its questions (each with a few options to pick, and always room for
the user's own words). The call is *deferred* — Pydantic AI's ``CallDeferred`` — so the run ends on it,
with a ``DeferredToolRequests`` output instead of text. Three pieces make that a round trip:

- **out**: the adapter's event stream finishes such a run with an AG-UI interrupt of reason
  ``"questionnaire"`` (:func:`questionnaire_interrupt`): ``metadata.questionnaire`` is what the web
  chat renders as a form, ``response_schema`` what a channel that renders schemas (Slack's answer
  form) collects. The interrupt's id is the tool call's id.
- **in**: the client answers by resuming the run — a ``resume`` entry for that id whose payload is the
  answers (``{"<id>": "<option>" | ["<option>", …], "<id>_other": "<own words>"}``). The adapter
  publishes the turn's resume entries (:func:`set_resume_entries`) before the agent function runs.
- **back to the model**: the agent function passes ``deferred_tool_results(agent_history)`` to the
  next run, which turns those entries into the ``ask_user`` call's result. A turn where the user typed
  a message instead of answering resolves the call as unanswered, so the run can go on.

The interrupted turn's memory is kept as the SDK left it — the ``ask_user`` call without a result —
which is exactly the history Pydantic AI resumes deferred calls from.

Usage, in the agent::

    agent = Agent(model, tools=[ask_user_tool()], output_type=[str, DeferredToolRequests])

and in the registered agent function::

    agent.run_stream_events(
        user_input or None,  # a resume carries no new message: the answers are the input
        message_history=agent_history,
        deferred_tool_results=deferred_tool_results(agent_history),
    )
"""

from __future__ import annotations

import contextvars
from collections.abc import Sequence
from typing import Annotated, Any

from ag_ui.core import Interrupt, ResumeEntry
from pydantic_ai import DeferredToolResults, ModelRetry, Tool
from pydantic_ai.exceptions import CallDeferred
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from pydantic import BaseModel, Field, StringConstraints

#: ``Interrupt.reason`` of a questionnaire — what the web chat's reducer keys the form card on.
QUESTIONNAIRE_REASON = "questionnaire"
#: The tool's default name, and what the model is told to call.
ASK_USER = "ask_user"
#: Marks a deferred call as a questionnaire in ``DeferredToolRequests.metadata``, whatever the tool's name.
_MARKER = "ragbits_questionnaire"
#: The suffix of a question's free-text answer key.
OTHER_SUFFIX = "_other"
#: Longest answer accepted in the user's own words (the web form's ``maxLength``).
MAX_TEXT = 2000

_QuestionId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]


class Question(BaseModel):
    """One question for the user."""

    id: _QuestionId = Field(description="Short snake_case key, unique within the call, e.g. `departure_airport`.")
    question: str = Field(min_length=1, max_length=300, description="The question, as the user reads it.")
    options: list[Annotated[str, StringConstraints(min_length=1, max_length=75)]] = Field(
        default_factory=list,
        max_length=12,
        description="A few short answers that cover the likely ones. The user can always answer in their "
        "own words too, so never add an 'Other' option. Empty for an open question.",
    )
    multiple: bool = Field(default=False, description="The user may pick several options.")
    hint: str | None = Field(default=None, max_length=200, description="Optional one-line help under the question.")


_DESCRIPTION = (
    "Ask the user one or more questions on a form, and wait for their answers. Use it whenever you need "
    "facts from the user before you can go on (more than a quick yes/no): put every question you need "
    "right now in one call. The result lists each question with what the user picked (`selected`) and "
    "wrote (`text`); a question they left blank is `answered: false`. If the result says they replied "
    "in the chat instead, read their message."
)


#: Every name an ``ask_user`` tool was built under in this process (``ask_user_tool(name=…)``): how a
#: stored call is recognized on the next turn, where the deferral's marker no longer exists.
_names: set[str] = {ASK_USER}


def ask_user_tool(*, name: str = ASK_USER, description: str = _DESCRIPTION) -> Tool:
    """The ``ask_user`` tool. The agent's ``output_type`` must include ``DeferredToolRequests``."""
    _names.add(name)

    async def ask_user(questions: list[Question], title: str | None = None) -> dict[str, Any]:
        """Ask the user questions on a form.

        Args:
            questions: The questions, in the order the user should read them (1 to 10).
            title: Optional heading for the form.
        """
        if not 1 <= len(questions) <= 10:
            raise ModelRetry("Ask between 1 and 10 questions in one call.")
        ids = [question.id for question in questions]
        if len(set(ids)) != len(ids):
            raise ModelRetry("Every question needs its own `id`.")
        if any(f"{qid}{OTHER_SUFFIX}" in ids for qid in ids):
            raise ModelRetry(f"A question `id` must not be another one's id plus `{OTHER_SUFFIX}`.")
        raise CallDeferred(metadata={_MARKER: True})

    return Tool(ask_user, name=name, description=description)


# ---------------------------------------------------------------------------------------------------
# out: the interrupt
# ---------------------------------------------------------------------------------------------------


def is_questionnaire(call: ToolCallPart, metadata: dict[str, dict[str, Any]] | None) -> bool:
    """Whether a deferred call is an ``ask_user`` call (by the marker its tool deferred with)."""
    return bool((metadata or {}).get(call.tool_call_id, {}).get(_MARKER))


def _questions(call: ToolCallPart) -> tuple[str | None, list[Question]]:
    args = call.args_as_dict()
    questions = [Question.model_validate(question) for question in args.get("questions") or []]
    title = args.get("title")
    return (title if isinstance(title, str) and title.strip() else None), questions


def response_schema(questions: Sequence[Question]) -> dict[str, Any]:
    """The answers' JSON schema: per question an enum (an array of them when ``multiple``) and an
    ``<id>_other`` text field; nothing is required, a blank question is simply unanswered."""
    properties: dict[str, Any] = {}
    for question in questions:
        label = {"title": question.question, **({"description": question.hint} if question.hint else {})}
        if question.options:
            choice = {"type": "string", "enum": list(question.options)}
            properties[question.id] = (
                {"type": "array", "items": choice, "minItems": 1, **label} if question.multiple else {**choice, **label}
            )
            properties[f"{question.id}{OTHER_SUFFIX}"] = {
                "type": "string",
                "maxLength": MAX_TEXT,
                "title": f"{question.question} (in your own words)",
            }
        else:
            properties[f"{question.id}{OTHER_SUFFIX}"] = {"type": "string", "maxLength": MAX_TEXT, **label}
    return {"type": "object", "properties": properties}


def questionnaire_interrupt(call: ToolCallPart) -> Interrupt:
    """The ``RUN_FINISHED`` interrupt asking the call's questions."""
    title, questions = _questions(call)
    return Interrupt(
        id=call.tool_call_id,
        tool_call_id=call.tool_call_id,
        reason=QUESTIONNAIRE_REASON,
        message=title or (questions[0].question if questions else None),
        metadata={
            "questionnaire": {
                **({"title": title} if title else {}),
                "questions": [question.model_dump(exclude_none=True) for question in questions],
            }
        },
        response_schema=response_schema(questions),
    )


# ---------------------------------------------------------------------------------------------------
# in: the turn's resume entries
# ---------------------------------------------------------------------------------------------------

# Published by the adapter for the turn, read by `deferred_tool_results` inside the agent function: the
# agent-function contract is core's and shared by every SDK, so this is not a sixth argument (the same
# reason `emit_artifact` reaches tool code through a ContextVar). Immutable default, never shared state.
_resume: contextvars.ContextVar[tuple[ResumeEntry, ...]] = contextvars.ContextVar("ragbits_pydantic_resume", default=())


def set_resume_entries(entries: Sequence[ResumeEntry] | None) -> contextvars.Token:
    """Publish this turn's ``resume`` entries; pass the token to :func:`reset_resume_entries`."""
    return _resume.set(tuple(entries or ()))


def reset_resume_entries(token: contextvars.Token) -> None:
    _resume.reset(token)


# ---------------------------------------------------------------------------------------------------
# back to the model: the call's result
# ---------------------------------------------------------------------------------------------------


def _pending_questionnaires(history: Sequence[ModelMessage]) -> list[ToolCallPart]:
    """The ``ask_user`` calls the history's last response left without a result — what the previous
    run ended on, recognized by tool name (see ``_names``)."""
    last = next((i for i in range(len(history) - 1, -1, -1) if isinstance(history[i], ModelResponse)), None)
    if last is None:
        return []
    answered = {
        part.tool_call_id
        for message in history[last + 1 :]
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    }
    return [
        part
        for part in history[last].parts
        if isinstance(part, ToolCallPart) and part.tool_name in _names and part.tool_call_id not in answered
    ]


def _clean_text(value: Any) -> str | None:
    return value.strip()[:MAX_TEXT] if isinstance(value, str) and value.strip() else None


def answers_result(call: ToolCallPart, payload: Any) -> dict[str, Any]:
    """The tool result for a call answered with ``payload`` — read against the call's own questions,
    so only offered options and bounded text reach the model."""
    _, questions = _questions(call)
    answer = payload if isinstance(payload, dict) else {}
    rows: list[dict[str, Any]] = []
    for question in questions:
        picked = answer.get(question.id)
        picked = picked if isinstance(picked, list) else [picked]
        selected = list(dict.fromkeys(p for p in picked if isinstance(p, str) and p in question.options))
        if not question.multiple:
            selected = selected[:1]
        text = _clean_text(answer.get(f"{question.id}{OTHER_SUFFIX}"))
        row: dict[str, Any] = {"id": question.id, "question": question.question, "answered": bool(selected or text)}
        if selected:
            row["selected"] = selected
        if text:
            row["text"] = text
        rows.append(row)
    return {"answered": any(row["answered"] for row in rows), "answers": rows}


_NOT_ANSWERED = {
    "answered": False,
    "note": "The user did not fill in the form; they replied in the chat instead — read their message.",
}
_DECLINED = {"answered": False, "note": "The user dismissed the questions without answering."}


def deferred_tool_results(agent_history: Sequence[ModelMessage]) -> DeferredToolResults | None:
    """The results of the ``ask_user`` calls the previous run ended on, for this run — or ``None``
    when it ended on none.

    Each call gets the answers of the turn's ``resume`` entry addressing it; a call the turn answers
    no way (the user typed a message instead) or declined resolves as unanswered, so the run never
    stalls on a form nobody will fill in any more.
    """
    pending = _pending_questionnaires(agent_history)
    if not pending:
        return None
    entries = {entry.interrupt_id: entry for entry in _resume.get()}
    results: dict[str, Any] = {}
    for call in pending:
        entry = entries.get(call.tool_call_id)
        if entry is None:
            results[call.tool_call_id] = _NOT_ANSWERED
        elif entry.status != "resolved":
            results[call.tool_call_id] = _DECLINED
        else:
            results[call.tool_call_id] = answers_result(call, entry.payload)
    return DeferredToolResults(calls=results)
