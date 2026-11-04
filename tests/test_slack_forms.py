"""[ADR 0212, ADR 0215, #426] The combined answer form: questions a turn stopped on, answered together in one
Slack modal, validated against the schemas kept server-side and resumed once.

Pinned, end to end through a location's real turn (rb2-auth, the Slack store, the runtime): the asker
alone is offered *Answer in a form*; opening it puts only an opaque token in ``private_metadata``;
a submission is answered in its acknowledgement — required fields and the schema checked, errors
keyed by ``block_id`` — and only a valid one by the asker, of the very view opened, claims the row and
resumes the turn with the schema's payload; a forged, cross-workspace, duplicate or expired
submission resumes nothing; Decline still cancels; a schema Slack cannot collect falls back to Decline.
And through the signed interactions route: the acknowledgement carries the errors or closes the form.
"""

# ruff: noqa: F811 — `world` is imported as the fixture these tests build on

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import timedelta
from urllib.parse import urlencode

from rb2.slack.forms import FIELD_ACTION, FORM_CALLBACK, form_fields, form_view, read_submission
from rb2.slack.handler import NOT_THE_ASKER
from rb2.slack.interactions import DECLINE_ANSWER, OPEN_FORM
from rb2.slack.store import Pending, ThreadStore

from tests.test_slack_channel import SECRET, TEAM, _signed, channel_app  # noqa: F401
from tests.test_slack_locations import _channel, _enable, _handle, _msg, world  # noqa: F401

TRIP = {
    "type": "object",
    "properties": {
        "depart": {"type": "string", "format": "date", "title": "Departure"},
        "budget": {"type": "number", "minimum": 0, "maximum": 5000, "title": "Budget"},
        "room": {"enum": ["single", "double"]},
        "bags": {"type": "boolean"},
    },
    "required": ["depart", "budget", "room"],
}


class FormWeb:
    def __init__(self) -> None:
        self.opened: list[dict] = []

    async def views_open(self, *, trigger_id: str, view: dict) -> dict:
        self.opened.append({"trigger_id": trigger_id, "view": view})
        return {"ok": True, "view": {"id": f"V{len(self.opened)}"}}


def _values(**answers) -> dict:
    """``view.state.values`` for the TRIP form's four fields, by position."""
    shapes = {
        "q0f0": {"selected_date": answers.get("depart")},
        "q0f1": {"value": answers.get("budget")},
        "q0f2": {"selected_option": {"value": answers["room"]} if "room" in answers else None},
        "q0f3": {"selected_option": {"value": answers["bags"]} if "bags" in answers else None},  # always sent
    }
    return {"values": {block: {FIELD_ACTION: value} for block, value in shapes.items()}}


async def _asked(state, user: str = "UBOB"):
    channel = _channel(state, "FRM")
    await _enable(state, channel)
    state["slack"].web = FormWeb()
    state["agent"].interrupt_next = True
    state["agent"].interrupt_schema = TRIP
    await _handle(state, _msg(state, user, "plan the trip", channel=channel, ts="1.0"))
    return state["slack"].buttons()


async def _open(state, token: str, user: str = "UBOB"):
    payload = {
        "user": {"id": user},
        "trigger_id": "trig-1",
        "response_url": "https://hooks.slack.com/actions/form",
    }
    await state["handler"].open_form(state["store"], state["slack"], state["settings"], payload, {"value": token})


def _submission(state, view_id: str, token: str, values: dict, user: str = "UBOB", team: str | None = None) -> dict:
    return {
        "type": "view_submission",
        "team": {"id": team or state["team"]},
        "user": {"id": user},
        "view": {"id": view_id, "callback_id": FORM_CALLBACK, "private_metadata": token, "state": values},
    }


async def _submit(state, payload: dict):
    checked = await state["handler"].form_submission(state["store"], state["settings"], payload).check()
    if checked.pending is not None:
        await state["handler"].answer_form(
            state["runtime"],
            state["store"],
            state["slack"],
            state["settings"],
            checked.pending,
            checked.answers,
            token=checked.token,
        )
    return checked


async def test_a_form_is_offered_opened_validated_and_resumed_once(world):
    buttons = await _asked(world)
    assert set(buttons) == {OPEN_FORM, DECLINE_ANSWER} and buttons[OPEN_FORM] == buttons[DECLINE_ANSWER]
    token = buttons[OPEN_FORM]
    assert world["slack"].ephemerals[-1]["user"] == "UBOB"

    await _open(world, token)
    (opened,) = world["slack"].web.opened
    view = opened["view"]
    assert opened["trigger_id"] == "trig-1" and view["private_metadata"] == token
    assert "single" in json.dumps(view) and "single" not in view["private_metadata"]

    # Missing required fields and an out-of-range number go back on their fields; nothing resumes.
    checked = await _submit(world, _submission(world, "V1", token, _values(budget="9000")))
    assert checked.ack == {
        "response_action": "errors",
        "errors": {"q0f0": "This one is required.", "q0f1": "At most 5000.", "q0f2": "This one is required."},
    }
    assert len(world["agent"].turns) == 1

    checked = await _submit(
        world, _submission(world, "V1", token, _values(depart="2026-11-12", budget="1188.5", room="1", bags="true"))
    )
    assert checked.ack == {"response_action": "clear"}
    resumed = world["agent"].turns[-1]
    ((entry,),) = [resumed["resume"]]
    assert entry.interrupt_id == "int-1" and entry.status == "resolved"
    assert entry.payload == {"depart": "2026-11-12", "budget": 1188.5, "room": "double", "bags": True}
    assert resumed["principal"].is_service_account

    # The same submission again, or after it was answered: nothing.
    again = await _submit(world, _submission(world, "V1", token, _values(depart="2026-11-12", budget="1", room="0")))
    assert again.ack["response_action"] == "update" and again.pending is None
    assert len(world["agent"].turns) == 2


async def test_only_the_asker_of_the_very_view_in_this_workspace_answers(world):
    token = (await _asked(world))[OPEN_FORM]
    await _open(world, token, user="UCAROL")  # someone else's click opens nothing
    assert world["slack"].web.opened == [] and world["slack"].responses[-1]["text"].startswith("Only <@UBOB>")
    await _open(world, token)
    good = _values(depart="2026-11-12", budget="100", room="0")

    for payload in (
        _submission(world, "V1", token, good, user="UCAROL"),  # not the asker
        _submission(world, "V-forged", token, good),  # not the view opened
        _submission(world, "V1", "not-a-token", good),  # nothing behind it
        _submission(world, "V1", token, good, team="T-other"),  # another workspace
    ):
        checked = await _submit(world, payload)
        assert checked.pending is None and checked.ack["response_action"] == "update"
    assert "Only the person who asked" in json.dumps(
        (await _submit(world, _submission(world, "V1", token, good, user="UCAROL"))).ack
    )
    assert NOT_THE_ASKER and len(world["agent"].turns) == 1
    assert (await _submit(world, _submission(world, "V1", token, good))).pending is not None


async def test_an_expired_form_resumes_nothing(world):
    world["settings"] = replace(world["settings"], pending_ttl_s=0)
    token = (await _asked(world))[OPEN_FORM]
    await _open(world, token)
    assert world["slack"].web.opened == []  # expired before it could open
    checked = await _submit(world, _submission(world, "V1", token, _values(depart="2026-11-12", budget="1", room="0")))
    assert checked.pending is None and len(world["agent"].turns) == 1


async def test_decline_still_cancels_a_form_question(world):
    buttons = await _asked(world)
    payload = {"user": {"id": "UBOB"}, "response_url": "https://hooks.slack.com/actions/x"}
    await world["handler"].answer(
        world["runtime"],
        world["store"],
        world["slack"],
        world["settings"],
        payload,
        {"value": buttons[DECLINE_ANSWER]},
        decline=True,
    )
    assert [(e.interrupt_id, e.status) for e in world["agent"].turns[-1]["resume"]] == [("int-1", "cancelled")]
    await _open(world, buttons[OPEN_FORM])
    assert world["slack"].web.opened == []  # the declined question has no form left


def test_several_questions_are_one_form_and_unsupported_shapes_are_none():
    fields = form_fields([TRIP, {"enum": ["aisle", "window"], "title": "Seat"}, {"type": "boolean"}])
    assert [f.block_id for f in fields] == ["q0f0", "q0f1", "q0f2", "q0f3", "q1f0", "q2f0"]
    view = form_view("t", ["Trip", "Seat", "Insurance?"], fields)
    assert [b["type"] for b in view["blocks"]].count("header") == 3 and view["private_metadata"] == "t"
    values = {
        "values": {
            "q0f0": {FIELD_ACTION: {"selected_date": "2026-11-12"}},
            "q0f1": {FIELD_ACTION: {"value": "10"}},
            "q0f2": {FIELD_ACTION: {"selected_option": {"value": "0"}}},
            # Slack sends every input block, an untouched optional one with nothing selected.
            "q0f3": {FIELD_ACTION: {"type": "radio_buttons", "selected_option": None}},
            "q1f0": {FIELD_ACTION: {"selected_option": {"value": "1"}}},
            "q2f0": {FIELD_ACTION: {"selected_option": {"value": "false"}}},
        }
    }
    read = read_submission(fields, 3, values)
    assert read.errors == {} and read.answers == [
        {"depart": "2026-11-12", "budget": 10.0, "room": "single"},
        "window",
        False,
    ]
    # A forged option index, a non-integer for an integer, a nested object: refused or not a form.
    assert read_submission(
        fields, 3, {"values": {**values["values"], "q1f0": {FIELD_ACTION: {"selected_option": {"value": "7"}}}}}
    ).errors == {"q1f0": "Pick one of the options."}
    counted = form_fields([{"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}])
    assert read_submission(counted, 1, {"values": {"q0f0": {FIELD_ACTION: {"value": "1.5"}}}}).errors == {
        "q0f0": "Write a whole number."
    }
    for unsupported in (
        {"type": "object", "properties": {"a": {"type": "object"}}},
        {"type": "string"},
        {"oneOf": []},
        "x",
    ):
        assert form_fields([unsupported]) is None


# --- through the signed interactions route -----------------------------------------------------------


def _submitted(payload: dict) -> tuple[bytes, dict[str, str]]:
    # Slack gives every interaction its own trigger_id, so two clicks are never the same request.
    raw = urlencode({"payload": json.dumps({"trigger_id": uuid.uuid4().hex, **payload})}).encode()
    body, headers = _signed(raw)
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    return body, headers


def test_the_route_answers_a_submission_in_its_acknowledgement(channel_app):
    import asyncio

    client, _recorder = channel_app
    store = ThreadStore(client.app.state.db)
    pending = Pending(
        kind="choice",
        team_id=TEAM,
        channel_id="C1",
        channel_type="channel",
        thread_ts="1.0",
        slack_user="U1",
        tenant_id="corp",
        user_id="acct_location",
        conversation_id="conv-1",
        user_text="plan",
        data={"interrupts": ["int-1"], "form": True, "schemas": [TRIP], "questions": ["Trip"], "view_id": "V9"},
    )
    loop = asyncio.new_event_loop()
    token = loop.run_until_complete(store.put_pending(pending, ttl=timedelta(minutes=5)))
    loop.close()
    view = {"id": "V9", "callback_id": FORM_CALLBACK, "private_metadata": token}

    def submit(values: dict, *, team: str = TEAM) -> dict:
        payload = {
            "type": "view_submission",
            "team": {"id": team},
            "user": {"id": "U1"},
            "view": {**view, "state": values},
        }
        body, headers = _submitted(payload)
        answer = client.post("/slack/interactions", content=body, headers=headers)
        assert answer.status_code == 200
        return answer.json() if answer.content else {}

    assert submit(_values(budget="10"))["errors"]["q0f0"] == "This one is required."
    assert submit(_values(depart="2026-11-12", budget="10", room="0"), team="T-other") == {}
    assert submit(_values(depart="2026-11-12", budget="10", room="0")) == {"response_action": "clear"}
    # The resume runs after the acknowledgement; this app has no location for C1, so it never starts —
    # and the form stands open again for the asker, rather than being spent on nothing.
    import time

    deadline = time.monotonic() + 5
    peek = asyncio.new_event_loop()
    try:
        while peek.run_until_complete(store.peek_pending(token)) is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert peek.run_until_complete(store.peek_pending(token)) is not None
    finally:
        peek.close()
    body, headers = _signed(
        urlencode({"payload": json.dumps({"type": "view_submission", "view": view})}).encode(), secret="wrong"
    )
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    assert client.post("/slack/interactions", content=body, headers=headers).status_code == 401


async def test_an_open_overlapping_a_submission_refuses_the_stale_view(world, monkeypatch):
    token = (await _asked(world))[OPEN_FORM]
    await _open(world, token)
    store = world["store"]
    real = store.hold_pending

    async def reopened_first(*args, **kwargs):
        # A second Open lands between the submission's check and its claim.
        await store.note_pending(token, view_id="V2")
        return await real(*args, **kwargs)

    monkeypatch.setattr(store, "hold_pending", reopened_first)
    good = _values(depart="2026-11-12", budget="1", room="0")
    stale = await _submit(world, _submission(world, "V1", token, good))
    assert stale.pending is None and len(world["agent"].turns) == 1
    monkeypatch.setattr(store, "hold_pending", real)
    assert (await _submit(world, _submission(world, "V2", token, good))).pending is not None


async def test_a_resume_that_never_starts_leaves_the_form_to_submit_again(world, monkeypatch):
    from rb2.core.runtime import ConversationBusy

    token = (await _asked(world))[OPEN_FORM]
    await _open(world, token)
    runtime = world["runtime"]
    real = runtime.run_turn
    calls = {"n": 0}

    async def busy_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConversationBusy("c")
        return await real(*args, **kwargs)

    monkeypatch.setattr(runtime, "run_turn", busy_once)
    good = _values(depart="2026-11-12", budget="1", room="0")
    first = await _submit(world, _submission(world, "V1", token, good))
    assert first.pending is not None and len(world["agent"].turns) == 1  # admitted nothing
    second = await _submit(world, _submission(world, "V1", token, good))
    assert second.pending is not None and len(world["agent"].turns) == 2  # the same form, answered now
    assert (await _submit(world, _submission(world, "V1", token, good))).pending is None


async def test_a_failing_response_url_never_costs_the_resume(world, monkeypatch):
    token = (await _asked(world))[OPEN_FORM]
    await _open(world, token)

    async def broken(*args, **kwargs):
        raise RuntimeError("response_url gone")

    monkeypatch.setattr(world["slack"], "respond", broken)
    await _submit(world, _submission(world, "V1", token, _values(depart="2026-11-12", budget="1", room="0")))
    assert len(world["agent"].turns) == 2 and world["agent"].turns[-1]["resume"]


def test_a_schema_with_any_constraint_the_form_cannot_enforce_is_not_a_form():
    def one(**field) -> dict:
        return {"type": "object", "properties": {"a": field}, "required": ["a"]}

    for unsupported in (
        one(type="number", multipleOf=5),
        one(type="number", exclusiveMinimum=0),
        one(type="string", const="x"),
        one(type="string", minLength=5, maxLength=2),
        one(type="number", minimum=10, maximum=1),
        one(type="array", items={"enum": ["a"]}, minItems=3, maxItems=1),
        one(enum=["", "b"]),
        one(enum=["a", "a"]),
        one(enum=["   "]),
        one(type="string", format="email"),
        one(type="number", minimum=float("inf")),
        {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]},
        {"type": "object", "properties": {"a": {"type": "string"}}, "if": {}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "dependencies": {}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "oneOf": []},
    ):
        assert form_fields([unsupported]) is None, unsupported


def test_values_are_read_strictly():
    fields = form_fields([TRIP])
    base = _values(depart="2026-11-12", budget="10", room="0")["values"]

    def errors(**blocks) -> dict:
        return read_submission(fields, 1, {"values": {**base, **blocks}}).errors

    assert errors(q0f0={FIELD_ACTION: {"selected_date": "2026-1-2"}}) == {"q0f0": "Pick a date."}
    assert errors(q0f0={FIELD_ACTION: {"selected_date": "2026-02-30"}}) == {"q0f0": "Pick a date."}
    assert errors(q0f1={FIELD_ACTION: {"value": "9" * 400}}) == {"q0f1": "Write a number."}
    assert errors(q0f1={FIELD_ACTION: {"value": "1e3"}}) == {"q0f1": "Write a number."}
    assert errors(q0f1={FIELD_ACTION: {"value": ""}}) == {"q0f1": "This one is required."}
    assert errors(q0f2="not-a-block") == {"q0f2": "Answer this one again."}
    missing = {name: value for name, value in base.items() if name != "q0f2"}
    assert read_submission(fields, 1, {"values": missing}).errors == {"q0f2": "Answer this one again."}
    assert read_submission(fields, 1, {"values": base}).errors == {}  # the optional boolean left empty


async def test_an_admitted_resume_is_never_released_when_spending_the_row_fails(world, monkeypatch):
    token = (await _asked(world))[OPEN_FORM]
    await _open(world, token)

    async def broken(_token):
        raise RuntimeError("disk full")

    monkeypatch.setattr(world["store"], "finish_pending", broken)
    good = _values(depart="2026-11-12", budget="1", room="0")
    assert (await _submit(world, _submission(world, "V1", token, good))).pending is not None
    assert len(world["agent"].turns) == 2  # the admitted turn ran and rendered
    # Still held: the same answers cannot resume it a second time.
    assert (await _submit(world, _submission(world, "V1", token, good))).pending is None
    assert len(world["agent"].turns) == 2


async def test_a_cancellation_after_admission_cancels_the_handle_and_keeps_the_row_held(world, monkeypatch):
    import asyncio

    import pytest

    token = (await _asked(world))[OPEN_FORM]
    await _open(world, token)
    runtime = world["runtime"]
    real = runtime.run_turn
    handles = []

    async def admitted(*args, **kwargs):
        handle = await real(*args, **kwargs)
        cancel = handle.cancel
        handle.cancelled_by_test = False

        def spy() -> None:
            handle.cancelled_by_test = True
            cancel()

        handle.cancel = spy
        handles.append(handle)
        return handle

    async def cancelled(_token):
        raise asyncio.CancelledError

    monkeypatch.setattr(runtime, "run_turn", admitted)
    monkeypatch.setattr(world["store"], "finish_pending", cancelled)
    good = _values(depart="2026-11-12", budget="1", room="0")
    with pytest.raises(asyncio.CancelledError):
        await _submit(world, _submission(world, "V1", token, good))
    (handle,) = handles
    assert handle.cancelled_by_test
    assert await world["store"].peek_pending(token) is None  # held, never released for a second resume
