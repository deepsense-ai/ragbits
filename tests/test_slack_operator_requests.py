"""[ADR 0213] *Ask an operator* and the Home tab, end to end with real rb2-auth, rb2-permissions,
rb2-connections and the Slack store, and a fake Slack that records every call (no workspace).

Pinned: a never-enabled location's refusal carries a signed *Ask an operator*; a click registers its
person once, tells the operators — only through what the application configured — at most once per
window, and a forged or another workspace's value registers nothing; the console lists who asked;
enabling the location (by an operator, or the automatic policy) DMs each asker once, a failed DM is
retried by the sweep and two deliverers send it once. The Home tab says whether the viewer is linked,
lists only enabled locations Slack says they are in, names a location's reachable connections by display
name only, and lists none when Slack cannot say.
"""

# ruff: noqa: F811 — `world` and `locations` are imported as the fixtures these tests build on

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from rb2.slack import SlackChannel
from rb2.slack.home import home_view
from rb2.slack.operator_requests import (
    ALREADY_ASKED,
    ASK_EXPIRED,
    ASK_NOT_MEMBER,
    ASK_OPERATOR,
    ASKED,
    NOTIFY_EVERY,
    OperatorAsks,
    ask_value,
    deliver_completion_dms,
)
from rb2.slack.store import OPERATOR_ASKS, SLACK

from tests.test_slack_auto_locations import AutoSlack
from tests.test_slack_location_connections import _record_credentials, locations  # noqa: F401
from tests.test_slack_locations import (  # noqa: F401
    _act,
    _admin,
    _channel,
    _enable,
    _handle,
    _linked_person,
    _msg,
    world,
)


class DMWeb:
    def __init__(self) -> None:
        self.opened: list[str] = []
        self.published: list[tuple[str, dict]] = []
        self.member_of: dict[str, list[str]] = {}
        self.fail_open = 0
        self.membership_error = False

    async def conversations_open(self, *, users: str) -> dict:
        if self.fail_open:
            self.fail_open -= 1
            raise RuntimeError("ratelimited")
        self.opened.append(users)
        return {"ok": True, "channel": {"id": f"D-{users}"}}

    async def users_conversations(self, *, user, types, exclude_archived, limit, cursor=None) -> dict:
        if self.membership_error:
            raise RuntimeError("missing_scope")
        return {"ok": True, "channels": [{"id": c} for c in self.member_of.get(user, [])], "response_metadata": {}}

    async def views_publish(self, *, user_id: str, view: dict) -> dict:
        self.published.append((user_id, view))
        return {"ok": True}

    async def conversations_info(self, *, channel: str) -> dict:
        return {"ok": True, "channel": {"is_channel": True, "name": channel.lower()}}


@pytest.fixture
def asking(world):
    slack = AutoSlack()
    slack.web = DMWeb()
    world["slack"] = slack
    notified: list = []

    async def notifier(request) -> None:
        notified.append(request)

    world["notified"] = notified
    world["channel"] = SlackChannel(
        world["settings"],
        client_factory=lambda tokens: slack,
        operator_channel="COPS",
        notify_operators=notifier,
    )
    return world


async def _click(state, value: str, user: str, *, channel: str | None = None) -> None:
    """A click on the button in ``channel`` (the one ``value`` names, by default) by ``user``, who
    Slack says is in it."""
    target = channel or value.split(":")[1]
    members = state["slack"].web.member_of.setdefault(user, [])
    if target not in members:
        members.append(target)
    payload = {
        "user": {"id": user},
        "channel": {"id": target},
        "response_url": f"https://hooks.slack.com/actions/{user}",
    }
    await state["channel"]._ask_operator(
        state["runtime"], state["slack"], payload, {"action_id": ASK_OPERATOR, "value": value}
    )


def _dms(state) -> list[tuple[str, str]]:
    return [(channel, text) for channel, _ts, text in state["slack"].posts if channel.startswith("D-")]


async def test_a_never_enabled_refusal_offers_a_signed_ask(asking):
    state = asking
    channel = _channel(state, "ASK")
    await _handle(state, _msg(state, "UBEN", "hi", channel=channel, ts="1.0"))
    (blocks,) = [b for b in state["slack"].blocks if b]
    (button,) = [e for block in blocks if block["type"] == "actions" for e in block["elements"]]
    assert button["action_id"] == ASK_OPERATOR
    assert button["value"] == ask_value(state["settings"].signing_secret, state["team"], channel)


async def test_asking_registers_once_and_tells_operators_once_per_window(asking):
    state = asking
    channel = _channel(state, "ASK")
    await _handle(state, _msg(state, "UBEN", "hi", channel=channel, ts="1.0"))
    value = ask_value(state["settings"].signing_secret, state["team"], channel)

    await asyncio.gather(_click(state, value, "UBEN"), _click(state, value, "UBEN"))
    await _click(state, value, "UCHEN")
    texts = [r["text"] for r in state["slack"].responses]
    assert sorted(texts) == sorted([ASKED, ALREADY_ASKED, ASKED])
    assert all(not r["replace_original"] for r in state["slack"].responses)  # said to the clicker alone
    # Told once, through exactly what the application configured.
    ops = [text for c, _ts, text in state["slack"].posts if c == "COPS"]
    assert len(ops) == 1 and channel in ops[0] and len(state["notified"]) == 1
    assert state["notified"][0].channel_id == channel and state["notified"][0].asks == 1

    (listed,) = [p for p in await _admin(state).locations() if p.id == channel]
    facts = {fact.label: fact.value for fact in listed.facts}
    assert facts["Asked an operator"] == "2 person(s)"


async def test_the_window_lets_operators_be_told_again_later(asking):
    state = asking
    channel = _channel(state, "WIN")
    value = ask_value(state["settings"].signing_secret, state["team"], channel)
    await _click(state, value, "UBEN")

    def age(txn) -> None:
        row = txn.get(OPERATOR_ASKS, (state["team"], channel))
        row["notified_at"] = row["notified_at"] - NOTIFY_EVERY
        txn.put(OPERATOR_ASKS, (state["team"], channel), row)

    await state["runtime"].db.awrite(age, SLACK.module_id, replicate=False)
    await _click(state, value, "UCHEN")
    assert len(state["notified"]) == 2


async def test_a_forged_or_foreign_value_registers_nothing(asking):
    state = asking
    channel = _channel(state, "FRG")
    for value in (
        f"{state['team']}:{channel}:deadbeef",
        ask_value("another-secret", state["team"], channel),
        ask_value(state["settings"].signing_secret, "T-OTHER", channel),
    ):
        await _click(state, value, "UBEN", channel=channel)
    # A real button clicked in another channel than the one it names.
    await _click(state, ask_value(state["settings"].signing_secret, state["team"], channel), "UBEN", channel="COTHER")
    assert [r["text"] for r in state["slack"].responses] == [ASK_EXPIRED] * 4
    assert await OperatorAsks(state["store"]).summary(state["team"]) == {} and state["notified"] == []


async def test_someone_slack_does_not_place_in_the_channel_cannot_ask(asking):
    state = asking
    channel = _channel(state, "NM")
    payload = {"user": {"id": "UOUT"}, "channel": {"id": channel}, "response_url": "https://hooks.slack.com/x"}
    value = ask_value(state["settings"].signing_secret, state["team"], channel)
    await state["channel"]._ask_operator(state["runtime"], state["slack"], payload, {"value": value})
    assert state["slack"].responses[-1]["text"] == ASK_NOT_MEMBER and state["notified"] == []


async def test_a_swept_request_still_lists_who_asked(asking):
    state = asking
    channel = _channel(state, "SWP")
    await _handle(state, _msg(state, "UBEN", "hi", channel=channel, ts="1.0"))
    await _click(state, ask_value(state["settings"].signing_secret, state["team"], channel), "UBEN")
    await state["store"].drop_request(state["team"], channel)  # what thirty quiet days do
    (listed,) = [p for p in await _admin(state).locations() if p.id == channel]
    assert (
        listed.status == "requested" and {f.label: f.value for f in listed.facts}["Asked an operator"] == "1 person(s)"
    )
    await _act(state, "dismiss", channel)
    assert [p for p in await _admin(state).locations() if p.id == channel] == []


async def test_enabling_dms_each_asker_once_and_retries_what_failed(asking):
    state = asking
    channel = _channel(state, "ON")
    value = ask_value(state["settings"].signing_secret, state["team"], channel)
    for user in ("UBEN", "UCHEN"):
        await _click(state, value, user)
    state["slack"].web.fail_open = 1  # the first DM attempt is rate limited
    from rb2.core.channel import ChannelAction
    from rb2.slack.admin import LocationAdministration

    administration = LocationAdministration(state["runtime"], state["store"], state["settings"], state["slack"])
    await administration.act(
        ChannelAction(name="enable", by="ops@corp.example", location=channel, arguments={"channel_type": "channel"})
    )
    assert len(_dms(state)) == 1  # one sent, one failed and kept due

    # Two sweeps at once deliver the remaining one once, and nothing is ever sent twice.
    sent = await asyncio.gather(
        deliver_completion_dms(state["runtime"], state["store"], state["slack"], state["team"]),
        deliver_completion_dms(state["runtime"], state["store"], state["slack"], state["team"]),
    )
    assert sum(sent) == 1 and sorted(c for c, _ in _dms(state)) == ["D-UBEN", "D-UCHEN"]
    assert all("I'm on in" in text for _, text in _dms(state))
    await administration.act(ChannelAction(name="disable", by="ops", location=channel))
    await administration.act(ChannelAction(name="enable", by="ops", location=channel))
    assert len(_dms(state)) == 2


async def test_no_dm_says_a_location_is_on_when_it_is_not_or_to_someone_who_left(asking):
    state = asking
    off, left = _channel(state, "OFF2"), _channel(state, "LEFT")
    for channel in (off, left):
        await _click(state, ask_value(state["settings"].signing_secret, state["team"], channel), "UBEN")
    await _enable(state, off)
    await _enable(state, left)
    from rb2.slack.operator_requests import location_enabled

    for channel in (off, left):
        await location_enabled(state["runtime"], state["store"], None, state["team"], channel)
    await _act(state, "disable", off)
    state["slack"].web.member_of["UBEN"] = [off]  # left the other one
    sent = await deliver_completion_dms(state["runtime"], state["store"], state["slack"], state["team"])
    assert sent == 0 and _dms(state) == []
    await _act(state, "enable", off, channel_type="channel")  # on again: the DM still due goes out now
    await deliver_completion_dms(state["runtime"], state["store"], state["slack"], state["team"])
    assert [c for c, _ in _dms(state)] == ["D-UBEN"] and left not in _dms(state)[0][1]


async def test_the_automatic_policy_dms_the_askers_too(asking):
    state = asking
    state["settings"] = replace(state["settings"], auto_enable_channels=True)
    channel = _channel(state, "AUTO")
    await _click(state, ask_value(state["settings"].signing_secret, state["team"], channel), "UBEN")
    state["slack"].web.member_of.setdefault("UBEN", []).append(channel)
    await _handle(state, _msg(state, "UCHEN", "now?", channel=channel, ts="2.0"))
    assert [c for c, _ in _dms(state)] == ["D-UBEN"]


# --- the Home tab --------------------------------------------------------------------------------------


async def _home(state, user: str) -> str:
    view = await home_view(state["runtime"], state["store"], state["settings"], state["slack"], user)
    assert view["type"] == "home"
    return str(view)


async def test_home_lists_only_enabled_locations_the_viewer_is_in(asking):
    state = asking
    mine, theirs, off = _channel(state, "MINE"), _channel(state, "THEIRS"), _channel(state, "OFF")
    for channel in (mine, theirs, off):
        await _enable(state, channel)
    await _act(state, "disable", off)
    state["slack"].web.member_of["UBEN"] = [mine, off, "CNOTAPLACE"]
    home = await _home(state, "UBEN")
    assert f"<#{mine}>" in home and theirs not in home and f"<#{off}>" not in home
    assert "isn't connected to ragbits" in home  # an unlinked viewer is told how to link

    state["slack"].web.membership_error = True
    home = await _home(state, "UBEN")
    assert mine not in home and "couldn't check which channels" in home


async def test_home_says_a_linked_viewer_runs_as_themselves(asking):
    state = asking
    alice, _ = await _linked_person(state, "alice")
    home = await _home(state, alice)
    assert "is connected to ragbits" in home and "your own" in home


async def test_home_names_a_locations_reachable_connections_by_display_name_only(locations):
    state = locations
    slack = AutoSlack()
    slack.web = DMWeb()
    state["slack"] = slack
    channel = _channel(state, "REACH")
    await _enable(state, channel)
    await _act(state, "bind_connection", channel, connection="weather")
    slack.web.member_of["UBEN"] = [channel]
    home = await _home(state, "UBEN")
    assert "Weather" in home and "project-weather-key" not in home and "Drive" not in home
