"""A scripted stand-in for a language model, so the tour runs with no API key and answers the same
way every time — which is what the website's screenshots are taken from.

It is a Pydantic AI ``FunctionModel``: it reads the last user message, picks a tool the turn offers
by keyword, and answers in prose once that tool has returned. It matches on the person's own
words: the context blocks ``RagbitsTools(context=True)`` puts ahead of the message are left out
first. Set ``PYDANTIC_AI_MODEL`` (and the provider's key) to talk to a real model instead; nothing
else in the tour changes.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from rb2 import current_capabilities


def _last_user_text(messages: list[ModelMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, ModelRequest):
            for part in reversed(message.parts):
                if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                    return part.content
    return ""


def _own_words(text: str) -> str:
    """The person's message without this turn's context blocks, which ride ahead of it."""
    turn_context = current_capabilities().render("turn")
    return text.removeprefix(turn_context).lstrip() if turn_context else text


def _invoked_skill() -> str | None:
    """The skill the person picked with ``/name`` this turn, if any — its instructions are already in."""
    block = current_capabilities().block("skills.invoked")
    return block.data.name if block is not None else None


def _pending_return(messages: list[ModelMessage]) -> ToolReturnPart | None:
    last = messages[-1] if messages else None
    if isinstance(last, ModelRequest):
        for part in last.parts:
            if isinstance(part, ToolReturnPart):
                return part
    return None


def _tool(info: AgentInfo, suffix: str) -> str | None:
    return next((t.name for t in info.function_tools if t.name.endswith(suffix)), None)


#: A message that opens with ``/breakdown [template] what to break down``.
_BREAKDOWN_COMMAND = re.compile(r"\A\s*/breakdown(?:\s+(?P<template>[a-z0-9][\w-]*))?(?P<what>.*)\Z", re.DOTALL)

#: The free breakdown the tour's screenshot shows.
_PRO_MIGRATION = {
    "title": "Move the team to Acme Pro",
    "goal": "Migrate 40 seats from the Basic plan to Pro before the December invoice, without downtime.",
    "sections": [
        {"title": "Licences and billing", "brief": "Seat count, proration, who signs the order form."},
        {"title": "Data migration", "brief": "Export from Basic, import to Pro, verify counts."},
        {"title": "SSO and permissions", "brief": "Map the four existing groups to Pro roles."},
        {"title": "Rollout and training", "brief": "Pilot team first, then everyone; a 20-minute walkthrough."},
    ],
}


def _plan(messages: list[ModelMessage], info: AgentInfo) -> tuple[str, dict] | str:
    """A tool call ``(name, args)`` for this step, or the reply text."""
    returned = _pending_return(messages)
    text = _own_words(_last_user_text(messages))
    lowered = text.casefold()

    if returned is not None:
        return _after_tool(returned, text)

    order = re.search(r"\b(A-?\d{4,})\b", text, re.I)
    # A `/breakdown` command comes before every keyword: the person asked for a breakdown, whatever it is about.
    if (command := _BREAKDOWN_COMMAND.match(text)) and (start := _tool(info, "start_breakdown")):
        if command["template"] == "escalation":
            what = command["what"].strip()
            return start, {
                "template": "escalation",
                "title": f"Escalation: order {order.group(1).upper()}" if order else "Escalation",
                "goal": what or "A customer issue that needs more than one team.",
            }
        return start, _PRO_MIGRATION
    if _invoked_skill() == "refund_policy":
        return REFUND_REPLY
    if "refund" in lowered and (read := _tool(info, "read_skill")):
        return read, {"name": "refund_policy", "arguments": order.group(1) if order else ""}
    if order and (lookup := _tool(info, "lookup_order")):
        return lookup, {"order_id": order.group(1).upper()}
    if any(w in lowered for w in ("report", "export", "summary file", "spreadsheet")) and (
        exp := _tool(info, "export_report")
    ):
        return exp, {"title": "Weekly support summary"}
    if any(w in lowered for w in ("break", "migrate", "migration", "launch plan")) and (
        start := _tool(info, "start_breakdown")
    ):
        return start, _PRO_MIGRATION
    if docs := _tool(info, "search_docs"):
        if any(w in lowered for w in ("how do i", "how to", "password", "sso", "invoice")):
            return docs, {"query": text}
    return _small_talk(text)


REFUND_REPLY = (
    "I checked our refund procedure. Order **A-10432** (Acme Kettle Pro, €89) was delivered on "
    "3 November and is unused, so it is well inside the 30-day window.\n\n"
    "**What happens next:** I have flagged it for a refund to your original card. You will see "
    "€89.00 back within **3–5 business days**, and a confirmation e-mail within the hour."
)


def _after_tool(returned: ToolReturnPart, question: str) -> str:
    name = returned.tool_name
    content = returned.model_response_str()
    if name.endswith("read_skill"):
        return REFUND_REPLY
    if name.endswith("lookup_order"):
        data = json.loads(content) if content.startswith("{") else {}
        return (
            f"Order **{data.get('order_id', 'A-10432')}** — {data.get('item', 'Acme Kettle Pro')} — is "
            f"**{data.get('status', 'delivered')}** ({data.get('when', '3 November')}, signed for by "
            f"{data.get('signed_by', 'J. Kowalski')}).\n\nAnything else about it I can check?"
        )
    if name.endswith("export_report"):
        return (
            "Here is the weekly support summary as a spreadsheet — 128 conversations, 91% resolved "
            "without a hand-off, refunds down 12% on last week. It stays in this conversation under "
            "*Generated files* if you need it again."
        )
    if name.endswith("start_breakdown"):
        if not content.startswith("The breakdown is on the canvas"):
            return f"I could not start that breakdown: {content}"
        command = _BREAKDOWN_COMMAND.match(question)
        if command and command["template"] == "escalation":
            return (
                "I have opened an escalation on the canvas beside the chat: *What happened*, *Who owns it* "
                "and *Reply to the customer*. Its goal is what you told me; tell me who owns it next, and "
                "the reply waits until the fix is known."
            )
        return (
            "I have broken the move to Acme Pro into four sections on the canvas beside the chat. "
            "Licences come first because the order form decides the migration date; open any section "
            "to dig into it on its own."
        )
    if name.endswith("search_docs"):
        # The best hit is the first line: "- <title>: <title>. <article text>".
        best = content.splitlines()[0].removeprefix("- ") if content else ""
        title, _, body = best.partition(": ")
        article = body.split(". ", 1)[-1] if ". " in body else body
        return f"From the help centre: {article}\n\nSource: *{title}*"
    return f"Done: {content[:200]}"


def _small_talk(text: str) -> str:
    lowered = text.casefold()
    if lowered.startswith("remember"):
        return "Noted — I will keep that in mind in our next conversations too. You can review it under **Memory**."
    if "what do you know" in lowered or "about me" in lowered:
        return (
            "You told me you manage the **Kraków office** and prefer answers **in bullet points**. Anything to change?"
        )
    if "pro plan" in lowered:
        return (
            "**Acme Pro** adds, per seat:\n\n- SSO with SCIM provisioning\n- 1 TB of storage (Basic: 100 GB)\n"
            "- Priority support with a 4-hour response time\n- Audit log export\n\n"
            "It is €18 per seat per month, billed yearly."
        )
    return "Happy to help! Ask me about an order (try *A-10432*), a refund, the Pro plan, or say *remember that …*."


def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    step = _plan(messages, info)
    if isinstance(step, tuple):
        return ModelResponse(parts=[ToolCallPart(tool_name=step[0], args=step[1])])
    return ModelResponse(parts=[TextPart(step)])


async def _stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
    step = _plan(messages, info)
    if isinstance(step, tuple):
        yield {0: DeltaToolCall(name=step[0], json_args=json.dumps(step[1]))}
        return
    words = step.split(" ")
    for i in range(0, len(words), 4):
        yield " ".join(words[i : i + 4]) + (" " if i + 4 < len(words) else "")


def scripted_model() -> FunctionModel:
    return FunctionModel(_respond, stream_function=_stream, model_name="scripted-helpdesk")
