"""Resuming a v1 tool through the real v2 HTTP and storage boundaries."""

import json

import pytest
from fastapi.testclient import TestClient
from ragbits.agents import Agent
from ragbits.agents.hooks import create_confirmation_hook
from rb2.adapters.ragbits import RagbitsAgentAdapter, RagbitsFunctionAdapter, prepare_agent, run_context
from rb2.core.store import AguiStore
from rb2.serve.app import build_fastapi_app

from .test_ragbits_real_agent import BOOKED, USAGE, FakeLLM, book
from .test_serve_api import _run_payload, _sse_events


def _calls(*airlines):
    return [
        {
            "tool_calls": [
                {"id": f"c{i}", "type": "function", "name": "book", "arguments": json.dumps({"airline": airline})}
                for i, airline in enumerate(airlines)
            ]
        },
        USAGE,
    ]


@pytest.fixture(params=["agent", "function"])
def booking(db_conn, tenant, monkeypatch, request):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    BOOKED.clear()
    scripts = []

    def make_agent():
        return Agent(
            llm=FakeLLM([scripts.pop(0), [{"response": "Done."}, USAGE]]),
            prompt="Terse.",
            tools=[book],
            hooks=[create_confirmation_hook(tool_names=["book"])],
        )

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        agent = prepare_agent(make_agent(), agent_history)
        handle = agent.run_streaming(user_input, context=run_context())
        async for item in handle:
            yield item
        yield handle

    adapter = (
        RagbitsAgentAdapter(agent_factory=make_agent) if request.param == "agent" else RagbitsFunctionAdapter(fn=fn)
    )
    app = build_fastapi_app(adapters={"ragbits": adapter}, db=db_conn)
    with TestClient(app) as client:

        def run(*airlines, answers=None, thread="booking", edits=None):
            payload: dict = _run_payload(thread, "book LOT", agent="ragbits")
            if answers:
                entries: list[dict] = [
                    {"interruptId": key, "status": "resolved", "payload": {"approved": answer}}
                    for key, answer in answers
                ]
                if edits is not None:
                    entries[0]["payload"]["editedArgs"] = edits
                payload["resume"] = entries
            scripts[:] = [_calls(*airlines)]
            events = _sse_events(client.post("/agui", json=payload).text)
            return events[-1]

        yield run


def _card(event):
    assert event["type"] == "RUN_FINISHED", event
    return event["outcome"]["interrupts"][0]["id"]


def test_replay_duplicate_and_cross_thread_answers_are_rejected(booking):
    card = _card(booking("LOT"))
    decision = (card, True)
    assert booking("LOT", answers=[decision], thread="other")["code"] == "invalid_resume"
    assert booking("LOT", answers=[decision, decision])["code"] == "invalid_resume"
    assert BOOKED == []
    assert booking("LOT", answers=[decision])["type"] == "RUN_FINISHED"
    assert booking("LOT", answers=[decision])["code"] == "invalid_resume"
    fresh = _card(booking("LOT"))
    assert fresh != card
    assert booking("LOT", answers=[decision])["code"] == "invalid_resume"
    assert BOOKED == [("LOT",)]


@pytest.mark.parametrize("answer", [False, "false", 1])
def test_decline_and_non_boolean_answers_do_not_authorize(booking, answer):
    card = _card(booking("LOT"))
    assert booking("LOT", answers=[(card, answer)])["type"] == "RUN_FINISHED"
    assert BOOKED == []


def test_changed_arguments_require_a_new_decision(booking):
    card = _card(booking("LOT"))
    new_card = _card(booking("KLM", answers=[(card, True)]))
    assert new_card != card
    assert BOOKED == []
    assert booking("KLM", answers=[(new_card, True)])["type"] == "RUN_FINISHED"
    assert BOOKED == [("KLM",)]


def test_two_identical_model_calls_cannot_spend_one_approval_twice(booking):
    card = _card(booking("LOT"))
    assert booking("LOT", "LOT", answers=[(card, True)])["type"] == "RUN_FINISHED"
    assert BOOKED == [("LOT",)]


def test_other_actor_and_edited_arguments_cannot_spend_an_approval(booking, db_conn, tenant):
    card = _card(booking("LOT"))
    assert AguiStore(db_conn).claim_resumes(tenant, "booking", "other-user", [card]) is None
    assert booking("LOT", answers=[(card, True)], edits={"airline": "KLM"})["code"] == "invalid_resume"
    assert BOOKED == []
    assert booking("LOT", answers=[(card, True)])["type"] == "RUN_FINISHED"
    assert BOOKED == [("LOT",)]


def test_partial_batch_does_not_consume_the_remaining_decisions(booking):
    first = booking("LOT", "KLM")
    cards = {i["metadata"]["arguments"]["airline"]: i["id"] for i in first["outcome"]["interrupts"]}
    assert booking("LOT", answers=[(cards["LOT"], True)])["code"] == "invalid_resume"
    assert BOOKED == []
    answers = [(cards["KLM"], False), (cards["LOT"], True)]
    assert booking("LOT", "KLM", answers=answers)["type"] == "RUN_FINISHED"
    assert BOOKED == [("LOT",)]


def test_a_decline_wins_for_identical_calls(booking):
    cards = booking("LOT", "LOT")["outcome"]["interrupts"]
    assert len(cards) == 2 and cards[0]["id"] != cards[1]["id"]
    answers = [(cards[0]["id"], True), (cards[1]["id"], False)]
    assert booking("LOT", answers=answers)["type"] == "RUN_FINISHED"
    assert BOOKED == []


def test_a_new_turn_invalidates_old_cards(booking):
    first = _card(booking("LOT"))
    second = _card(booking("KLM"))
    assert booking("LOT", answers=[(first, True)])["code"] == "invalid_resume"
    assert booking("KLM", answers=[(second, True)])["type"] == "RUN_FINISHED"
    assert BOOKED == [("KLM",)]


def test_mounted_chat_receives_original_id_only_once(db_conn, tenant, monkeypatch):
    from rb2.adapters.ragbits import RagbitsChatAdapter

    from .test_serve_ragbits_confirmations import Guarded

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(adapters={"desk": RagbitsChatAdapter(interface=Guarded(), sdk="desk")}, db=db_conn)
    with TestClient(app) as client:
        payload = _run_payload("chat", "send", agent="desk")
        card = _card(_sse_events(client.post("/agui", json=payload).text)[-1])
        assert card != "c-1"
        payload["resume"] = [{"interruptId": card, "status": "resolved", "payload": {"approved": True}}]
        events = _sse_events(client.post("/agui", json=payload).text)
        assert any(e.get("delta") == "sent" for e in events)
        assert _sse_events(client.post("/agui", json=payload).text)[-1]["code"] == "invalid_resume"
