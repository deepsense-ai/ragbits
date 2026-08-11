"""AG-UI demo server for the ragbits chat UI.

A self-contained FastAPI app that speaks the AG-UI protocol (``ag-ui-protocol``) and emits canonical
event sequences for a handful of flows so the ragbits chat UI (in AG-UI mode) can demonstrate every
part of the protocol working end to end:

* ``text``         - streaming text (+ a usage + a follow-up-suggestions custom event)
* ``image``        - an outbound image (``CUSTOM ragbits.image``) + a source reference
* ``thinking``     - reasoning / thinking (``REASONING_*``) then a final answer
* ``planning``     - a live plan (``ACTIVITY_SNAPSHOT activityType="PLAN"``) + tool calls
* ``confirmation`` - human-in-the-loop confirmation via a ``RUN_FINISHED`` interrupt outcome
                     (reason ``tool_call``), answered through the ``resume`` array of the next run
* ``escalation``   - a structured escalation/handoff via a ``RUN_FINISHED`` interrupt outcome
                     (reason ``escalation``)
* ``demo``         - several of the above in a single run

It emits plain ``ag_ui`` events plus the namespaced ``ragbits.*`` ``CUSTOM`` events reserved for
things the base protocol has no event for (outbound images, usage, references, follow-ups). Anything
AG-UI covers natively — including human-in-the-loop confirmation and escalation, which ride on
``RUN_FINISHED`` interrupt outcomes — uses the protocol shape. It has no ragbits Python imports;
those custom-event names are just the contract the frontend fold expects.

It also serves the few non-chat endpoints the UI needs to initialise (``/api/config``,
``/api/feedback``) so the whole demo runs against this single backend with no real ragbits install.

Run:
    cd server && uv run uvicorn server:app --reload --port 8100

Endpoints:
    ``POST /agui``             AG-UI ``RunAgentInput`` in, SSE event stream out.
    ``GET  /api/config``       minimal UI config so the chat UI initialises.
    ``POST /api/feedback``     accepts (and drops) a rating — see the note on the handler.
    ``DELETE /api/feedback``   accepts (and drops) an un-rating (?conversation_id=…&message_id=…).
    ``POST /api/bug-reports``  accepts (and drops) a bug report.
    ``GET  /health``           liveness probe.

Scenario selection is driven either by ``forwardedProps.scenario`` or by a keyword in the user's
message ("image", "think", "plan", "confirm", "escalate", "demo"); the default is ``text``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

from ag_ui.core import (
    ActivitySnapshotEvent,
    BaseEvent,
    CustomEvent,
    Interrupt,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateSnapshotEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.core.events import (
    ReasoningEndEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    ReasoningStartEvent,
    RunFinishedInterruptOutcome,
)
from ag_ui.encoder import EventEncoder
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

app = FastAPI(title="AG-UI demo server")

# The frontend dev server runs on another origin; allow everything for the demo.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Small, self-contained image so the multimodal flow works offline (a labelled SVG as a data URI).
_DEMO_IMAGE = (
    "data:image/svg+xml;utf8,"
    "<svg xmlns='http://www.w3.org/2000/svg' width='480' height='240'>"
    "<rect width='480' height='240' fill='%234f46e5'/>"
    "<text x='240' y='130' font-family='sans-serif' font-size='28' fill='white' "
    "text-anchor='middle'>AG-UI demo image</text></svg>"
)


def _new_id() -> str:
    return uuid.uuid4().hex


def _pick_scenario(payload: RunAgentInput) -> str:
    """Resolve the scenario from forwardedProps, else infer from the last user message."""
    fwd = payload.forwarded_props or {}
    if isinstance(fwd, dict) and fwd.get("scenario"):
        return str(fwd["scenario"]).lower()

    last_user = next(
        (m for m in reversed(payload.messages or []) if getattr(m, "role", None) == "user"),
        None,
    )
    text = ""
    if last_user is not None and isinstance(last_user.content, str):
        text = last_user.content.lower()

    for keyword, scenario in (
        ("demo", "demo"),
        ("image", "image"),
        ("picture", "image"),
        ("think", "thinking"),
        ("reason", "thinking"),
        ("plan", "planning"),
        ("confirm", "confirmation"),
        ("escalate", "escalation"),
        ("handoff", "escalation"),
    ):
        if keyword in text:
            return scenario
    return "text"


def _resume_approval(payload: RunAgentInput) -> bool | None:
    """The approval decision from the resume array, or None if this run resumes nothing."""
    if not payload.resume:
        return None
    entry = payload.resume[0]
    if entry.status != "resolved":
        return False
    payload_dict = entry.payload if isinstance(entry.payload, dict) else {}
    return bool(payload_dict.get("approved"))


# --------------------------------------------------------------------------------------------------
# Scenario generators - each yields ag_ui events (the encoder turns them into SSE frames).
# --------------------------------------------------------------------------------------------------


async def _stream_text(message_id: str, text: str, *, chunk: int = 6, delay: float = 0.03) -> AsyncIterator[Any]:
    yield TextMessageStartEvent(message_id=message_id, role="assistant")
    for i in range(0, len(text), chunk):
        yield TextMessageContentEvent(message_id=message_id, delta=text[i : i + chunk])
        await asyncio.sleep(delay)
    yield TextMessageEndEvent(message_id=message_id)


async def _scenario_text(message_id: str) -> AsyncIterator[Any]:
    async for e in _stream_text(
        message_id,
        "Sure! This reply is being streamed token-by-token over the AG-UI protocol "
        "(TEXT_MESSAGE_START / CONTENT / END) and rendered live in the React UI.",
    ):
        yield e
    yield CustomEvent(
        name="ragbits.usage",
        value={
            "usage": {
                "gpt-4o": {
                    "n_requests": 1,
                    "estimated_cost": 0.0021,
                    "prompt_tokens": 312,
                    "completion_tokens": 64,
                    "total_tokens": 376,
                }
            }
        },
    )
    yield CustomEvent(
        name="ragbits.followup_messages",
        value={"messages": ["Show me an image", "Walk me through your reasoning", "Make a plan"]},
    )


async def _scenario_image(message_id: str) -> AsyncIterator[Any]:
    async for e in _stream_text(message_id, "Here is the chart you asked for:"):
        yield e
    # AG-UI multimodal is input-only; an outbound image rides on a namespaced custom event.
    yield CustomEvent(name="ragbits.image", value={"id": _new_id(), "url": _DEMO_IMAGE})
    yield CustomEvent(
        name="ragbits.reference",
        value={
            "title": "Q4 revenue dataset",
            "content": "Source rows used to build the chart.",
            "url": "https://example.com/q4",
        },
    )


async def _scenario_thinking(message_id: str) -> AsyncIterator[Any]:
    reasoning_id = _new_id()
    yield ReasoningStartEvent(message_id=reasoning_id)
    yield ReasoningMessageStartEvent(message_id=reasoning_id, role="reasoning")
    # Ten reasoning sentences streamed one per second, to exercise long-running REASONING_* output.
    for delta in [
        "Let me think about this carefully. ",
        "First, I'll restate what the user is actually asking for. ",
        "There seem to be a few distinct sub-questions bundled together here. ",
        "I should separate the factual parts from the parts that need judgement. ",
        "Next, I'll recall the relevant constraints and any edge cases that apply. ",
        "It's worth double-checking my assumptions before I commit to an approach. ",
        "Now I'll sketch the candidate solutions and weigh their trade-offs. ",
        "One option is simpler but less general; the other is more robust. ",
        "Given the context, I'll favour the approach that's easiest to verify. ",
        "Finally, I'll summarise the conclusion and give a clear, actionable answer.",
    ]:
        yield ReasoningMessageContentEvent(message_id=reasoning_id, delta=delta)
        await asyncio.sleep(1.0)
    yield ReasoningMessageEndEvent(message_id=reasoning_id)
    yield ReasoningEndEvent(message_id=reasoning_id)
    async for e in _stream_text(
        message_id,
        "Here's my answer: the reasoning above streamed via REASONING_* events and renders in the "
        "thinking panel, separate from this final text.",
    ):
        yield e


def _plan_tasks(statuses: dict[str, str]) -> dict[str, Any]:
    base = [
        ("t1", "Gather requirements", []),
        ("t2", "Draft the implementation", ["t1"]),
        ("t3", "Run the tests", ["t2"]),
    ]
    return {
        "tasks": [
            {
                "id": tid,
                "description": desc,
                "status": statuses.get(tid, "pending"),
                "order": i,
                "dependencies": deps,
            }
            for i, (tid, desc, deps) in enumerate(base)
        ]
    }


async def _scenario_planning(message_id: str) -> AsyncIterator[Any]:
    plan_msg = _new_id()
    yield ActivitySnapshotEvent(message_id=plan_msg, activity_type="PLAN", content=_plan_tasks({}))
    await asyncio.sleep(0.2)
    yield ActivitySnapshotEvent(
        message_id=plan_msg, activity_type="PLAN", content=_plan_tasks({"t1": "completed", "t2": "in_progress"})
    )

    # Five tool calls mid-plan, one per second -> each renders as a live update (START + RESULT on the
    # same tool-call id). Exercises a longer-running sequence of TOOL_CALL_* events.
    tool_calls = [
        ("search_docs", '{"query": "ag-ui events"}', "Found 3 matching documents."),
        ("fetch_page", '{"doc_id": "doc-1"}', "Fetched 1,204 words from doc-1."),
        ("extract_facts", '{"doc_id": "doc-1"}', "Extracted 7 candidate facts."),
        ("rank_results", '{"strategy": "relevance"}', "Re-ranked 7 facts by relevance."),
        ("summarize", '{"max_tokens": 200}', "Produced a 3-sentence summary."),
    ]
    for name, args, result in tool_calls:
        tool_id = _new_id()
        yield ToolCallStartEvent(tool_call_id=tool_id, tool_call_name=name)
        yield ToolCallArgsEvent(tool_call_id=tool_id, delta=args)
        yield ToolCallEndEvent(tool_call_id=tool_id)
        await asyncio.sleep(1.0)
        yield ToolCallResultEvent(message_id=_new_id(), tool_call_id=tool_id, content=result)

    yield ActivitySnapshotEvent(
        message_id=plan_msg,
        activity_type="PLAN",
        content=_plan_tasks({"t1": "completed", "t2": "completed", "t3": "completed"}),
    )
    async for e in _stream_text(message_id, "Plan complete - all three tasks finished."):
        yield e


async def _scenario_confirmation(
    message_id: str, payload: RunAgentInput, interrupts: list[Interrupt]
) -> AsyncIterator[Any]:
    approved = _resume_approval(payload)
    if approved is not None:
        # Second run: the user has answered via the resume array.
        if approved:
            tool_id = _new_id()
            yield ToolCallStartEvent(tool_call_id=tool_id, tool_call_name="delete_file")
            yield ToolCallEndEvent(tool_call_id=tool_id)
            yield ToolCallResultEvent(
                message_id=_new_id(), tool_call_id=tool_id, content="Tool executed after confirmation."
            )
            async for e in _stream_text(message_id, "Done - the confirmed action has been carried out."):
                yield e
        else:
            async for e in _stream_text(message_id, "Understood - I did not run the tool."):
                yield e
        return

    # First run: ask, then pause the run on a RUN_FINISHED interrupt outcome
    # (the AG-UI-native human-in-the-loop shape - no custom event involved).
    async for e in _stream_text(message_id, "This action needs your confirmation before I proceed:"):
        yield e
    interrupts.append(
        Interrupt(
            id=_new_id(),
            reason="tool_call",
            message="delete_file needs approval",
            metadata={
                "tool_name": "delete_file",
                "tool_description": "Permanently delete the selected file.",
                "arguments": {"path": "reports/q4-revenue.csv"},
            },
        )
    )


async def _scenario_escalation(message_id: str, interrupts: list[Interrupt]) -> AsyncIterator[Any]:
    async for e in _stream_text(message_id, "This looks like it needs a human specialist. Escalating now."):
        yield e
    # A structured handoff: an interrupt with reason "escalation" - never a string heuristic.
    interrupts.append(
        Interrupt(
            id=_new_id(),
            reason="escalation",
            message="Handing off to a human specialist.",
            metadata={
                "reason": "low_confidence",
                "target": {"queue": "tier2-support", "skill": "billing"},
                "priority": "high",
                "summary": "User disputes a charge the agent cannot verify; routing to billing tier-2.",
                "context_ref": f"{message_id}",
            },
        )
    )


async def _scenario_demo(message_id: str, payload: RunAgentInput, interrupts: list[Interrupt]) -> AsyncIterator[Any]:
    async for e in _scenario_thinking(_new_id()):
        yield e
    async for e in _scenario_planning(_new_id()):
        yield e
    async for e in _scenario_image(_new_id()):
        yield e
    async for e in _scenario_escalation(message_id, interrupts):
        yield e


async def _event_stream(payload: RunAgentInput) -> AsyncIterator[str]:
    encoder = EventEncoder()
    thread_id = payload.thread_id or _new_id()
    run_id = payload.run_id or _new_id()
    message_id = _new_id()
    scenario = _pick_scenario(payload)
    # Interrupts collected by the scenario; a non-empty list turns the final
    # RUN_FINISHED into an interrupt outcome (the run pauses for the user).
    interrupts: list[Interrupt] = []

    def enc(event: BaseEvent) -> str:
        return encoder.encode(event)

    try:
        yield enc(RunStartedEvent(thread_id=thread_id, run_id=run_id))
        # Keep a tiny bit of shared conversation state in sync (advisory).
        yield enc(StateSnapshotEvent(snapshot={"last_scenario": scenario}))

        if scenario == "image":
            gen = _scenario_image(message_id)
        elif scenario == "thinking":
            gen = _scenario_thinking(message_id)
        elif scenario == "planning":
            gen = _scenario_planning(message_id)
        elif scenario == "confirmation":
            gen = _scenario_confirmation(message_id, payload, interrupts)
        elif scenario == "escalation":
            gen = _scenario_escalation(message_id, interrupts)
        elif scenario == "demo":
            gen = _scenario_demo(message_id, payload, interrupts)
        else:
            gen = _scenario_text(message_id)

        async for event in gen:
            yield enc(event)

        outcome = RunFinishedInterruptOutcome(interrupts=interrupts) if interrupts else None
        yield enc(RunFinishedEvent(thread_id=thread_id, run_id=run_id, outcome=outcome))
    except Exception as exc:  # surface as an AG-UI run error rather than a broken stream
        yield enc(RunErrorEvent(message=str(exc), code="mock_server_error"))


@app.post("/agui")
async def agui(request: Request) -> StreamingResponse:
    """The single AG-UI run endpoint: POST a RunAgentInput, get back an SSE event stream."""
    payload = RunAgentInput.model_validate(await request.json())
    return StreamingResponse(_event_stream(payload), media_type="text/event-stream")


# --------------------------------------------------------------------------------------------------
# Non-chat endpoints the ragbits chat UI needs to initialise. The UI fetches ``/api/config`` on load
# and shows an "initialization" error if it fails, so we serve a minimal, self-contained config here
# (auth/upload/history all off). This keeps the demo a single backend - no real ragbits install
# needed. The chat turn itself streams from ``/agui`` above (the UI is in AG-UI mode).
# --------------------------------------------------------------------------------------------------

_CONFIG_RESPONSE: dict[str, Any] = {
    "feedback": {
        "like": {"enabled": True, "form": None},
        "dislike": {"enabled": True, "form": None},
        # The widget renders the vocabularies the server sends (the real server validates against
        # exactly these lists); mirrored here so the demo shows the same choices.
        "categories": ["incorrect", "incomplete", "unsafe", "unhelpful", "slow", "other"],
        "bug_report": {
            "enabled": True,
            "categories": ["wrong_answer", "broken_ui", "performance", "data_issue", "other"],
        },
    },
    "customization": None,
    "user_settings": {"form": None},
    "supports_upload": False,
    "debug_mode": False,
    "conversation_history": False,
    "show_usage": True,
    "authentication": {"enabled": False, "auth_types": [], "oauth2_providers": []},
}


@app.get("/api/config")
async def api_config() -> dict[str, Any]:
    """Minimal UI config so the chat UI initialises (auth, upload and history disabled)."""
    return _CONFIG_RESPONSE


@app.post("/api/feedback")
async def api_feedback(request: Request) -> dict[str, str]:
    """Accept (and ignore) a rating so the thumbs work in the demo.

    This backend has no database — the real implementation (``rb2.serve``) persists to
    ``message_feedback`` and validates against the caller's tenant. Every feedback route here exists
    only so the widget's optimistic UI resolves instead of rolling back mid-demo; the whole contract
    is stubbed rather than half of it, since a widget that can rate but not un-rate would leave a
    thumb lit that nothing is holding.
    """
    await request.body()
    return {"status": "ok"}


@app.delete("/api/feedback", status_code=204)
async def api_clear_feedback(conversation_id: str, message_id: str) -> None:
    """Accept (and ignore) an un-rating — see ``api_feedback``. Ids ride in the query string (a
    conversation id may contain a ``/``, which no path segment would match)."""


@app.post("/api/bug-reports", status_code=201)
async def api_bug_report(request: Request) -> dict[str, Any]:
    """Accept (and ignore) a bug report — see ``api_feedback``."""
    await request.body()
    return {"id": 0, "status": "new"}


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe."""
    return {"status": "ok"}
