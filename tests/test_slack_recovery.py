"""[ADR 0208] What a Slack reply says about whose access it uses, and what a refusal says about what
happened and who can fix it — written by the channel, never by the model.

Pinned: a location's first answer in a thread carries the context line naming the location — owed until an
answer actually reached the thread (a first attempt refused or failed does not spend it), said once,
said again after a start-over; never in a person's DM. Refusals tell never-enabled, disabled and
removed locations apart, name the location only by a Slack-safe name, point at a ragbits operator, and never
name a person's connections; a control someone else clicks names whose request it is.
"""

from __future__ import annotations

from ag_ui.core import RunErrorEvent
from rb2.slack.handler import DEACTIVATED, DISABLED, NOT_ENABLED, NOT_GRANTED, NOT_LINKED, REMOVED
from rb2.slack.i18n import tr
from rb2.slack.interactions import CONFIRM_TOOL, NOT_THE_ASKER_NAMED
from rb2.slack.renderer import LOCATION_CONTEXT

from tests.test_slack_locations import (  # noqa: F401 — the shared world fixture
    _act,
    _channel,
    _enable,
    _handle,
    _linked_person,
    _msg,
    _said,
    world,
)


def _stream_text(state, index: int = -1) -> str:
    return "".join(state["slack"].streams[index]["chunks"])


def _context(name: str) -> str:
    return f"_{LOCATION_CONTEXT.format(location=name)}_"


async def test_a_locations_first_answer_says_whose_access_it_used_once(world):  # noqa: F811
    channel = _channel(world, "CTX")
    await _enable(world, channel)
    await _handle(world, _msg(world, "UBOB", "first", channel=channel, ts="1.0"))
    assert _context(f"#room-{channel.lower()}") in _stream_text(world)
    await _handle(world, _msg(world, "UBOB", "reply", channel=channel, ts="1.1", thread_ts="1.0"))
    assert "access, not anyone's personal accounts" not in _stream_text(world)
    # A new thread is a new conversation: its first answer says it again.
    await _handle(world, _msg(world, "UBOB", "new thread", channel=channel, ts="2.0"))
    assert "not anyone's personal accounts" in _stream_text(world)


async def test_the_context_line_is_owed_until_an_answer_reached_the_thread(world):  # noqa: F811
    channel = _channel(world, "OWE")
    location = await _enable(world, channel)
    # A first message whose thread row was written and whose turn never answered (busy, failed).
    await world["store"].get_or_create_thread(
        world["team"], channel, "1.0", tenant_id=location.tenant_key, owner_user_id=location.user_id
    )
    await _handle(world, _msg(world, "UBOB", "again", channel=channel, ts="1.1", thread_ts="1.0"))
    assert "not anyone's personal accounts" in _stream_text(world)
    thread = await world["store"].get_thread(world["team"], channel, "1.0")
    assert thread.answered_at is not None


async def test_a_persons_dm_has_no_context_line(world):  # noqa: F811
    alice, _ = await _linked_person(world, "alice")
    await _handle(world, _msg(world, alice, "hi", channel=f"D{world['tag']}", ts="1.0", kind="im"))
    assert "personal accounts" not in _stream_text(world)


async def test_refusals_tell_what_happened_apart_and_point_at_a_ragbits_operator(world):  # noqa: F811
    never, off, gone = _channel(world, "NEV"), _channel(world, "OFF"), _channel(world, "GON")
    await _handle(world, _msg(world, "UBOB", "hi", channel=never, ts="1.0"))
    await _enable(world, off)
    await _act(world, "disable", off)
    await _handle(world, _msg(world, "UBOB", "hi", channel=off, ts="2.0"))
    removed = await _enable(world, gone)
    await world["auth"].delete_user(removed.user_id)
    await _handle(world, _msg(world, "UBOB", "hi", channel=gone, ts="3.0"))
    said = _said(world)
    assert said == [
        tr(NOT_ENABLED).format(location="this channel"),
        tr(DISABLED).format(location=f"#room-{off.lower()}"),
        tr(REMOVED).format(location=f"#room-{gone.lower()}"),
    ]
    assert len(set(said)) == 3 and all("administrator" in text for text in said)
    assert all("slack admin" not in text.lower() for text in said)  # never a Slack admin
    assert world["agent"].turns == []


async def test_an_unsafe_stored_name_is_never_put_into_mrkdwn(world):  # noqa: F811
    channel = _channel(world, "BAD")
    await _act(world, "enable", channel, channel_type="channel", name="<!channel> *pwn*")
    await _act(world, "disable", channel)
    await _handle(world, _msg(world, "UBOB", "hi", channel=channel, ts="1.0"))
    assert _said(world) == [tr(DISABLED).format(location="this channel")]


def test_person_refusals_name_the_fix_and_no_connection():
    linked = tr(NOT_LINKED).format(project_url="https://ragbits.example.com/")
    granted = tr(NOT_GRANTED).format(scope="connections:slack")
    assert "connect Slack" in linked and "In channels where I'm enabled" in linked
    assert "connections:slack" in granted and "administrator" in granted
    assert "administrator" in tr(DEACTIVATED) and "IT team" not in tr(DEACTIVATED)


async def test_someone_elses_control_names_whose_request_it_is(world):  # noqa: F811
    channel = _channel(world, "OWN")
    await _enable(world, channel)
    world["agent"].interrupt_next = True
    await _handle(world, _msg(world, "UBEN", "mail the team", channel=channel, ts="1.0"))
    token = world["slack"].buttons()[CONFIRM_TOOL]
    payload = {"user": {"id": "UCAROL"}, "response_url": "https://hooks.slack.com/actions/x"}
    await world["handler"].resume(
        world["runtime"], world["store"], world["slack"], world["settings"], payload, {"value": token}, approved=True
    )
    assert world["slack"].responses[-1]["text"] == NOT_THE_ASKER_NAMED.format(user="UBEN")
    assert len(world["agent"].turns) == 1


async def test_a_failed_first_answer_does_not_spend_the_context_line(world):  # noqa: F811
    channel = _channel(world, "FAIL")
    await _enable(world, channel)
    world["agent"].extra = [RunErrorEvent(message="the model is down")]
    await _handle(world, _msg(world, "UBOB", "first", channel=channel, ts="1.0"))
    assert (await world["store"].get_thread(world["team"], channel, "1.0")).answered_at is None
    world["agent"].extra = []
    await _handle(world, _msg(world, "UBOB", "again", channel=channel, ts="1.1", thread_ts="1.0"))
    assert "not anyone's personal accounts" in _stream_text(world)
    assert (await world["store"].get_thread(world["team"], channel, "1.0")).answered_at is not None
