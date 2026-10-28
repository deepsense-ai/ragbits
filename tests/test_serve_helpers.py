"""Pure tests for the serve layer's event helpers and the Claude → AG-UI mapper (no DB, no network)."""

from __future__ import annotations

import pytest
from ag_ui.core import RunAgentInput
from ag_ui.core.types import AssistantMessage as AguiAssistantMessage
from ag_ui.core.types import ResumeEntry
from ag_ui.core.types import UserMessage as AguiUserMessage
from claude_agent_sdk import AssistantMessage, UserMessage
from claude_agent_sdk.types import (
    StreamEvent,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from rb2.core.events import (
    SubagentProgress,
    event_to_wire,
    last_user_message,
    newest_user_messages,
    tool_display_event,
    usage_by_model_from_calls,
    user_message_event,
)
from rb2.adapters.claude import ClaudeAguiMapper


def _run_input(messages, resume: list[ResumeEntry] | None = None) -> RunAgentInput:
    return RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=messages,
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
        resume=resume,
    )


# What the widget posts to answer a tool confirmation (`ChatStore.respondToConfirmation`).
_RESUME = [ResumeEntry(interrupt_id="conf-1", status="resolved", payload={"approved": True})]


def _user(mid: str, content: str) -> AguiUserMessage:
    return AguiUserMessage(id=mid, role="user", content=content)


def _assistant(mid: str, content: str) -> AguiAssistantMessage:
    return AguiAssistantMessage(id=mid, role="assistant", content=content)


# --- events helpers -------------------------------------------------------------------------------


def test_event_to_wire_is_camel_case_without_nulls():
    wire = event_to_wire(user_message_event("m1", "hello"))
    assert wire["type"] == "CUSTOM"
    assert wire["name"] == "ragbits.user_message"
    assert wire["value"] == {"message_id": "m1", "content": "hello"}
    assert "rawEvent" not in wire and "raw_event" not in wire  # exclude_none, camelCase


def test_last_user_message_picks_trailing_user():
    run_input = _run_input([_user("u1", "first"), _assistant("a1", "hi"), _user("u2", "second")])
    assert last_user_message(run_input) == ("u2", "second")


def test_last_user_message_ignores_already_answered_history():
    """A run whose trailing entry is not a user message carries no new input — returning the old
    user message would duplicate it into the event log and into snapshot agent memory."""
    answered = _run_input([_user("u1", "first"), _assistant("a1", "hi")])
    assert last_user_message(answered) is None
    assert last_user_message(_run_input([])) is None


def test_newest_user_messages_keeps_only_the_new_input():
    messages = [_user("u1", "first"), _assistant("a1", "hi"), _user("u2", "a"), _user("u3", "b")]
    assert [m.id for m in newest_user_messages(_run_input(messages))] == ["u3"]
    assert newest_user_messages(_run_input([_assistant("a1", "hi")])) == []
    # already-answered history is not new input either (e.g. a reconnect re-post)
    assert newest_user_messages(_run_input([_user("u1", "first"), _assistant("a1", "hi")])) == []


def test_a_resume_run_never_carries_new_input():
    """ADR 0005: the resume answering an interrupt is not new input, wherever the replayed
    user message happens to sit. A tool-first confirmation (the agent interrupted before streaming
    any assistant text) leaves the already-answered message trailing — position alone would read
    it as new and duplicate it into the log and into snapshot agent memory."""
    tool_first = _run_input([_user("u1", "delete the file")], resume=_RESUME)
    assert last_user_message(tool_first) is None
    assert newest_user_messages(tool_first) == []

    # ...and the preamble shape (assistant text before the interrupt) stays classified as replay.
    with_preamble = _run_input([_user("u1", "delete the file"), _assistant("a1", "needs approval")], resume=_RESUME)
    assert last_user_message(with_preamble) is None
    assert newest_user_messages(with_preamble) == []


def test_usage_by_model_aggregates_and_prices_single_model():
    calls = [
        {"model": "m", "input_tokens": 10, "cached_tokens": 5, "output_tokens": 3},
        {"model": "m", "input_tokens": 2, "output_tokens": 1},
    ]
    by_model = usage_by_model_from_calls(calls, total_cost_usd=0.5)
    assert by_model == {
        "m": {
            "n_requests": 2,
            "prompt_tokens": 17,
            "completion_tokens": 4,
            "total_tokens": 21,
            "estimated_cost": 0.5,
        }
    }
    # two models -> the turn-level cost cannot be attributed, so it is omitted
    two = usage_by_model_from_calls(
        [{"model": "a", "input_tokens": 1, "output_tokens": 1}, {"model": "b", "input_tokens": 1, "output_tokens": 1}],
        total_cost_usd=0.5,
    )
    assert all("estimated_cost" not in v for v in two.values())


# --- Claude mapper: whole-message fallback (no partial stream events) -----------------------------


def test_mapper_complete_assistant_message_emits_block_triplets():
    mapper = ClaudeAguiMapper()
    events = mapper.map(
        AssistantMessage(
            content=[
                ThinkingBlock(thinking="hmm", signature="sig"),
                TextBlock(text="Hello!"),
                ToolUseBlock(id="tool-1", name="get_weather", input={"city": "Warsaw"}),
            ],
            model="claude-test-1",
        )
    )
    types = [e.type.value for e in events]
    assert types == [
        "REASONING_START",
        "REASONING_MESSAGE_START",
        "REASONING_MESSAGE_CONTENT",
        "REASONING_MESSAGE_END",
        "REASONING_END",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
    ]
    assert events[6].delta == "Hello!"
    assert events[8].tool_call_id == "tool-1" and events[8].tool_call_name == "get_weather"
    assert mapper.last_model == "claude-test-1"
    assert mapper.tool_calls == 1


def test_mapper_tool_result_from_user_message():
    mapper = ClaudeAguiMapper()
    events = mapper.map(UserMessage(content=[ToolResultBlock(tool_use_id="tool-1", content="18°C, sunny")]))
    assert len(events) == 1
    assert events[0].type.value == "TOOL_CALL_RESULT"
    assert events[0].tool_call_id == "tool-1"
    assert events[0].content == "18°C, sunny"


def test_mapper_user_prompt_string_is_not_echoed():
    assert ClaudeAguiMapper().map(UserMessage(content="my prompt")) == []


# --- Claude mapper: token-level streaming --------------------------------------------------------


def _stream(event: dict) -> StreamEvent:
    return StreamEvent(uuid="u", session_id="s", event=event)


def test_mapper_streaming_text_and_suppressed_duplicate():
    mapper = ClaudeAguiMapper()
    out = []
    out += mapper.map(_stream({"type": "message_start", "message": {"id": "msg_1", "model": "claude-test-1"}}))
    out += mapper.map(_stream({"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}))
    out += mapper.map(
        _stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hel"}})
    )
    out += mapper.map(
        _stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "lo"}})
    )
    out += mapper.map(_stream({"type": "content_block_stop", "index": 0}))
    types = [e.type.value for e in out]
    assert types == ["TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"]
    assert out[0].message_id == "msg_1:0"
    assert "".join(e.delta for e in out[1:3]) == "Hello"
    assert mapper.last_model == "claude-test-1"

    # the complete message that follows the partials is a duplicate -> silent
    assert mapper.map(AssistantMessage(content=[TextBlock(text="Hello")], model="claude-test-1")) == []


def test_mapper_streaming_tool_use_args():
    mapper = ClaudeAguiMapper()
    out = []
    out += mapper.map(
        _stream(
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "tool-9", "name": "get_weather"},
            }
        )
    )
    out += mapper.map(
        _stream(
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"ci'}}
        )
    )
    out += mapper.map(_stream({"type": "content_block_stop", "index": 1}))
    assert [e.type.value for e in out] == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END"]
    assert out[1].tool_call_id == "tool-9" and out[1].delta == '{"ci'
    assert mapper.tool_calls == 1


def test_mapper_streaming_thinking():
    mapper = ClaudeAguiMapper()
    out = []
    out += mapper.map(_stream({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}}))
    out += mapper.map(
        _stream({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "why"}})
    )
    out += mapper.map(_stream({"type": "content_block_stop", "index": 0}))
    assert [e.type.value for e in out] == [
        "REASONING_START",
        "REASONING_MESSAGE_START",
        "REASONING_MESSAGE_CONTENT",
        "REASONING_MESSAGE_END",
        "REASONING_END",
    ]


def test_mapper_subagent_messages_emit_whole_even_while_streaming():
    mapper = ClaudeAguiMapper()
    mapper.map(_stream({"type": "message_start", "message": {"id": "msg_1"}}))  # top-level streaming on
    # subagent partials are ignored ...
    sub_partial = StreamEvent(
        uuid="u2",
        session_id="s",
        event={"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        parent_tool_use_id="tool-parent",
    )
    assert mapper.map(sub_partial) == []
    # ... but the subagent's complete message still emits
    events = mapper.map(
        AssistantMessage(
            content=[TextBlock(text="sub result")], model="claude-test-1", parent_tool_use_id="tool-parent"
        )
    )
    assert [e.type.value for e in events] == ["TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"]


def test_subagent_progress_rejects_duplicate_id():
    progress = SubagentProgress()
    progress.add("planner", "Planning")
    # A second add with the same id would orphan the first row on the card — reject it.
    with pytest.raises(ValueError, match="already added"):
        progress.add("planner", "Planning again")


def test_subagent_progress_unknown_id_raises_friendly_keyerror():
    progress = SubagentProgress()
    with pytest.raises(KeyError, match="call add"):
        progress.mark("ghost", "completed")
    with pytest.raises(KeyError, match="call add"):
        progress.set("ghost", "completed")


def test_subagent_progress_mark_patches_the_right_row_index():
    progress = SubagentProgress()
    progress.add("planner", "Planning", status="in_progress")
    progress.add("expert_reviews", "Expert reviews", status="in_progress")
    delta = progress.mark("expert_reviews", "completed", summary="3 sources")
    # The second row is index 1 — the patch must target it, not the first row.
    assert {"op": "replace", "path": "/subagents/1/status", "value": "completed"} in delta.patch
    assert {"op": "replace", "path": "/subagents/1/summary", "value": "3 sources"} in delta.patch
    # The snapshot still reflects the mutation applied in place.
    rows = progress.snapshot().content["subagents"]
    assert rows[1]["status"] == "completed"
    assert rows[0]["status"] == "in_progress"


def test_run_error_event_classifies_provider_failures():
    """_run_error_event names rate-limit/timeout failures (duck-typed, no SDK import) so the
    frontend can present them sensibly, and falls back to a scrubbed agent_error otherwise."""
    from rb2.core.adapter import ContextWindowExceededError, RunFailure
    from rb2.core.runtime import _run_error_event

    class RateLimitError(Exception):
        status_code = 429

    class APITimeoutError(Exception):
        pass

    class WeirdError(Exception):  # a provider error carrying a 429 with an unrelated class name
        status = 429

    assert _run_error_event(RateLimitError("slow down")).code == "rate_limited"
    assert _run_error_event(WeirdError()).code == "rate_limited"
    assert _run_error_event(APITimeoutError("deadline")).code == "timeout"
    assert _run_error_event(ContextWindowExceededError("too long")).code == "context_limit"
    own = _run_error_event(RunFailure("**Down.**", code="app.down"))
    assert (own.code, own.message) == ("app.down", "**Down.**")

    generic = _run_error_event(ValueError("boom"))
    assert generic.code == "agent_error"
    # rate-limit/timeout messages are user-facing, not the raw provider string
    assert "slow down" not in _run_error_event(RateLimitError("slow down")).message


@pytest.mark.parametrize("code", ["turn_not_saved", "context_limit", ".x", "app."])
def test_a_run_failure_code_must_be_namespaced(code):
    """Core's own codes carry meaning in the widget, so an application's code cannot be one."""
    from rb2.core.adapter import RunFailure

    with pytest.raises(ValueError, match="namespaced"):
        RunFailure("Down.", code=code)


def test_cors_wildcard_is_rejected_at_build(monkeypatch):
    """Credentialed CORS can't use a wildcard origin (browsers refuse it), so the app fails loudly
    at construction rather than serving a config that can never work."""
    from rb2.core.config import cors_origins_defaulted
    from rb2.serve.app import build_fastapi_app

    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "*")
    with pytest.raises(RuntimeError, match="wildcard"):
        build_fastapi_app(adapters={})

    monkeypatch.delenv("AGUI_ALLOWED_ORIGINS", raising=False)
    assert cors_origins_defaulted() is True
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "https://app.example")
    assert cors_origins_defaulted() is False


# --- the allowlist left at its default (ADR 0052) ------------------------------------------------
#
# The default names this repo's Vite dev origins WITH credentials allowed. On a laptop that is the
# whole reason the examples run; on a deployment it means any process that can hold :5173 or :5175
# on a signed-in user's machine can call the server as them. It used to be a startup WARNING.


def test_a_defaulted_cors_allowlist_is_a_boot_error_off_a_local_origin(monkeypatch):
    from rb2.serve.app import build_fastapi_app

    monkeypatch.delenv("AGUI_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("BASE_URL", "https://app.example")

    with pytest.raises(RuntimeError, match="AGUI_ALLOWED_ORIGINS"):
        build_fastapi_app(adapters={})


@pytest.mark.parametrize(
    "base_url",
    [None, "http://localhost:8100", "http://127.0.0.1:8100/travel", "http://[::1]:8100"],
)
def test_the_dev_default_still_boots_on_a_local_origin(monkeypatch, base_url):
    """The condition is the origin, not the allowlist alone — `ragbits run` and every example must
    still start with nothing configured. That is what the default is for."""
    from rb2.serve.app import build_fastapi_app

    monkeypatch.delenv("AGUI_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in ("BASE_URL", "AGUI_HOST", "AGUI_PORT"):
        monkeypatch.delenv(var, raising=False)
    if base_url is not None:
        monkeypatch.setenv("BASE_URL", base_url)

    build_fastapi_app(adapters={})


@pytest.mark.parametrize("origins", ["https://app.example", ""])
def test_an_operator_who_answers_boots_including_the_empty_answer(monkeypatch, origins):
    """An empty allowlist is a deployment saying "nothing calls me cross-origin" — an answer, and
    the right one for a server that ships its own UI. Only the *unset* variable is refused."""
    from rb2.serve.app import build_fastapi_app

    monkeypatch.setenv("BASE_URL", "https://app.example")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", origins)

    build_fastapi_app(adapters={})


def test_the_no_auth_hatch_is_not_gated_on_the_cors_answer(monkeypatch):
    """`RAGBITS_AUTH_DISABLED` already refuses a reachable `http://` origin (ADR 0039), and on an
    `https://` one there is no session cookie for a dev origin to steal — so the CORS guard, which
    exists to protect a credential, does not fire on top of it."""
    from rb2.serve.app import build_fastapi_app

    monkeypatch.delenv("AGUI_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("BASE_URL", "https://app.example")

    build_fastapi_app(adapters={})


def test_mask_email_keeps_domain_and_masks_local_part():
    # Moved out of `google_groups` to `credentials` when it stopped being one caller's helper:
    # every log line in the package that touches an address goes through it now, because the
    # agent's log file is served by the console to any authenticated role (ADR 0071's logging
    # note). Same behaviour, one home.
    from rb2.auth.credentials import mask_email

    assert mask_email("alice@corp.example") == "a***@corp.example"
    assert mask_email("x@d.io") == "x***@d.io"
    # Malformed / missing never leaks whatever it was.
    assert mask_email(None) == "<redacted>"
    assert mask_email("not-an-email") == "<redacted>"


def test_tool_display_event_sends_only_the_parts_it_is_given():
    assert tool_display_event("c1", label="Drive", detail="Searching").value == {
        "toolCallId": "c1",
        "label": "Drive",
        "detail": "Searching",
    }
    assert tool_display_event("c1", failed=True).value == {"toolCallId": "c1", "failed": True}
    assert tool_display_event("c1", parent_tool_call_id="agent").value == {
        "toolCallId": "c1",
        "parentToolCallId": "agent",
    }
