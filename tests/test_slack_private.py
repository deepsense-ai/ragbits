"""[ADR 0214] Private personal work from a shared thread, end to end with real rb2-auth,
rb2-permissions, rb2-connections (a Gmail grant of the person's own) and the Slack store.

Pinned: only a linked asker is offered, and only they can start it; the private turn is a new
conversation the *person* owns, run as them with their own connection, started with their question
alone; nothing of it reaches the location's thread, history, memory, logs or file deliveries; the DM
offers the exact text, and only an explicit Share — rechecked against the person, the location's very
account and the person's membership — posts exactly that, formatting and parsing off; Keep private,
expiry, replay, a wrong clicker, a stopped or failed private run and a revoked link share nothing; a
later turn in the private thread can still offer Share; a post Slack refuses is said so, and one
Slack never answered is said to be unconfirmed — never "nothing was posted".
"""

# ruff: noqa: F811 — `world` is imported as the fixture these tests build on

from __future__ import annotations

import logging
from dataclasses import replace

import pytest
from ag_ui.core import CustomEvent, RunErrorEvent, TextMessageContentEvent
from rb2.slack import SlackChannel, ThreadKey
from rb2.slack.private import (
    ASK_PRIVATELY,
    KEEP_PRIVATE,
    SHARE_PRIVATE,
    SHARE_UNCONFIRMED,
    SHARED_NOTE,
)
from slack_sdk.errors import SlackApiError

from tests.test_slack_auto_locations import AutoSlack
from tests.test_slack_locations import _act, _channel, _enable, _handle, _linked_person, _msg, world  # noqa: F401

SECRET = "Memmo Alfama confirmed 3 rooms — booking ref ZX81"


class PrivateWeb:
    def __init__(self) -> None:
        self.member_of: dict[str, list[str]] = {}
        self.posted: list[dict] = []
        self.post_error: Exception | None = None

    async def conversations_open(self, *, users: str) -> dict:
        return {"ok": True, "channel": {"id": f"D{users}"}}

    async def users_conversations(self, *, user, types, exclude_archived, limit, cursor=None) -> dict:
        return {"ok": True, "channels": [{"id": c} for c in self.member_of.get(user, [])], "response_metadata": {}}

    async def chat_postMessage(self, **kwargs) -> dict:
        if self.post_error is not None:
            raise self.post_error
        self.posted.append(kwargs)
        return {"ok": True, "ts": f"shared-{len(self.posted)}"}

    async def conversations_info(self, *, channel: str) -> dict:
        return {"ok": True, "channel": {"is_channel": True, "name": channel.lower()}}


@pytest.fixture
def private(world):
    world["settings"] = replace(world["settings"], private_follow_ups=True)
    slack = AutoSlack()
    slack.web = PrivateWeb()
    world["slack"] = slack
    world["channel"] = SlackChannel(world["settings"], client_factory=lambda tokens: slack)
    world["channel"]._default_handler = world["handler"]
    return world


async def _asked_in_place(state, *, linked: bool = True):
    user, person = await _linked_person(state, "alice") if linked else (f"UNOBODY{state['tag']}", None)
    channel = _channel(state, "TRV")
    await _enable(state, channel)
    state["slack"].web.member_of[user] = [channel]
    await _handle(state, _msg(state, user, "did my hotel confirmation come?", channel=channel, ts="1.0"))
    return user, person, channel


def _offer(state):
    for ephemeral in reversed(state["slack"].ephemerals):
        for block in ephemeral["blocks"] or []:
            for element in block.get("elements", []) if block["type"] == "actions" else []:
                if element["action_id"] == ASK_PRIVATELY:
                    return ephemeral, element["value"]
    return None, None


async def _act_on(state, action_id: str, value: str, user: str) -> None:
    payload = {"user": {"id": user}, "team": {"id": state["team"]}, "response_url": "https://hooks.slack.com/x"}
    await state["channel"]._act(state["runtime"], payload, {"action_id": action_id, "value": value})


def _share_button(state, action_id: str = SHARE_PRIVATE) -> str | None:
    for blocks in reversed(state["slack"].blocks):
        for block in blocks or []:
            for element in block.get("elements", []) if block.get("type") == "actions" else []:
                if element["action_id"] == action_id:
                    return element["value"]
    return None


async def _go_private(state):
    user, person, channel = await _asked_in_place(state)
    _ephemeral, token = _offer(state)
    state["agent"].extra = [TextMessageContentEvent(message_id="x", delta=f" {SECRET}")]
    await _act_on(state, ASK_PRIVATELY, token, user)
    state["agent"].extra = []
    return user, person, channel


async def test_only_a_linked_asker_is_offered_and_only_they_can_start(private):
    state = private
    _user, _person, _channel_id = await _asked_in_place(state, linked=False)
    assert _offer(state) == (None, None)
    state["slack"].ephemerals.clear()
    user, _person, channel = await _asked_in_place(state)
    ephemeral, token = _offer(state)
    assert ephemeral["user"] == user and ephemeral["channel"] == channel
    turns = len(state["agent"].turns)
    await _act_on(state, ASK_PRIVATELY, token, f"UCAROL{state['tag']}")
    assert state["slack"].responses[-1]["text"].startswith("Only <@") and len(state["agent"].turns) == turns


async def test_the_private_turn_is_the_persons_own_and_nothing_reaches_the_location(private, caplog):
    state = private
    caplog.set_level(logging.DEBUG)
    user, person, channel = await _asked_in_place(state)
    location_turn = state["agent"].turns[-1]
    location_posts_before = [p for p in state["slack"].posts if p[0] == channel]
    location_streams_before = [s for s in state["slack"].streams if s["channel"] == channel]
    _e, token = _offer(state)
    state["agent"].extra = [TextMessageContentEvent(message_id="x", delta=f" {SECRET}")]
    await _act_on(state, ASK_PRIVATELY, token, user)

    private_turn = state["agent"].turns[-1]
    assert private_turn["principal"].user_id == person.user_id and not private_turn["principal"].is_service_account
    assert private_turn["mail"] == "alice's mail"  # her own connection, in her own run
    assert location_turn["mail"] is None and location_turn["principal"].is_service_account
    assert private_turn["conversation_id"] != location_turn["conversation_id"]
    assert private_turn["memory"] is None  # a new conversation: nothing of the location's memory
    # Started with her question alone.
    replay = await state["runtime"].read_conversation(person, private_turn["conversation_id"])
    assert len(replay["turns"]) == 1 and "hotel confirmation" in str(replay["turns"][0]["user"])

    # The location's thread got nothing of it: no post, no stream, no file delivery, no history.
    assert [p for p in state["slack"].posts if p[0] == channel] == location_posts_before
    assert [s for s in state["slack"].streams if s["channel"] == channel] == location_streams_before
    assert any(s["channel"].startswith("D") and SECRET in "".join(s["chunks"]) for s in state["slack"].streams)
    location_replay = await state["runtime"].read_conversation(
        location_turn["principal"], location_turn["conversation_id"]
    )
    assert SECRET not in str(location_replay)
    assert await state["runtime"].read_conversation(location_turn["principal"], private_turn["conversation_id"]) is None
    assert SECRET not in caplog.text and "alice's mail" not in caplog.text


async def test_sharing_posts_exactly_the_reviewed_text_with_parsing_off(private):
    state = private
    user, person, channel = await _go_private(state)
    token = _share_button(state)
    shown = [
        b for blocks in state["slack"].blocks if blocks for b in blocks if b.get("text", {}).get("type") == "plain_text"
    ]
    exact = shown[-1]["text"]["text"]
    assert SECRET in exact
    await _act_on(state, SHARE_PRIVATE, token, user)
    (posted,) = state["slack"].web.posted
    assert posted["channel"] == channel and posted["thread_ts"] == "1.0"
    assert posted["blocks"][0]["text"] == {"type": "plain_text", "text": exact, "emoji": False}
    assert (
        posted["mrkdwn"],
        posted["parse"],
        posted["unfurl_links"],
        posted["unfurl_media"],
        posted["link_names"],
    ) == (
        False,
        "none",
        False,
        False,
        False,
    )
    assert "Not automatically added" in str(posted["blocks"][1])
    (share,) = await state["store"].shares(state["team"], channel)
    assert share["account_id"] == person.user_id and share["ts"] == "shared-1"
    # The location's conversation and memory still never ran it.
    location_turn = next(t for t in state["agent"].turns if t["principal"].is_service_account)
    location_replay = await state["runtime"].read_conversation(
        location_turn["principal"], location_turn["conversation_id"]
    )
    assert SECRET not in str(location_replay)
    # Replay of the click: nothing twice.
    await _act_on(state, SHARE_PRIVATE, token, user)
    assert len(state["slack"].web.posted) == 1


async def test_keep_private_and_a_wrong_clicker_share_nothing(private):
    state = private
    user, _person, _channel_id = await _go_private(state)
    token = _share_button(state)
    await _act_on(state, SHARE_PRIVATE, token, f"UCAROL{state['tag']}")
    assert state["slack"].responses[-1]["text"].startswith("Only <@")
    await _act_on(state, KEEP_PRIVATE, token, user)
    assert "Kept private" in state["slack"].responses[-1]["text"]
    await _act_on(state, SHARE_PRIVATE, token, user)
    assert state["slack"].web.posted == []


async def test_an_expired_live_share_posts_nothing(private):
    from rb2.slack.store import PENDING, SLACK, now_utc

    state = private
    user, _person, _channel_id = await _go_private(state)
    token = _share_button(state)
    assert await state["store"].peek_pending(token) is not None  # a live, unused share

    def expire(txn) -> None:
        row = txn.get(PENDING, (token,))
        row["expires_at"] = now_utc()
        txn.put(PENDING, (token,), row)

    await state["runtime"].db.awrite(expire, SLACK.module_id, replicate=False)
    await _act_on(state, SHARE_PRIVATE, token, user)
    assert state["slack"].web.posted == [] and "expired" in state["slack"].responses[-1]["text"]


@pytest.mark.parametrize("change", ["disable", "leave", "unlink", "ungrant"])
async def test_a_share_is_rechecked_when_it_is_clicked(private, change):
    state = private
    user, person, channel = await _go_private(state)
    token = _share_button(state)
    if change == "disable":
        await _act(state, "disable", channel)
    elif change == "leave":
        state["slack"].web.member_of[user] = []
    elif change == "unlink":
        await state["directory"].unlink(user_id=person.user_id, provider="slack")
    else:
        await state["auth"].update_user_access(person.user_id, roles=["mailer"], disabled=False)
    await _act_on(state, SHARE_PRIVATE, token, user)
    assert state["slack"].web.posted == []


async def test_a_stopped_or_failed_private_run_offers_no_share(private):
    state = private
    user, _person, _channel_id = await _asked_in_place(state)
    _e, token = _offer(state)
    state["agent"].extra = [RunErrorEvent(message="the model is down")]
    blocks_before = len(state["slack"].blocks)
    await _act_on(state, ASK_PRIVATELY, token, user)
    assert all(_share_in(b) is False for b in state["slack"].blocks[blocks_before:])


def _share_in(blocks) -> bool:
    return any(
        element["action_id"] == SHARE_PRIVATE
        for block in blocks or []
        if block.get("type") == "actions"
        for element in block["elements"]
    )


async def test_a_later_turn_in_the_private_thread_can_still_share(private):
    state = private
    user, _person, _channel_id = await _go_private(state)
    # The DM root the private thread hangs off — the fake answers each post with ``post-<n>``.
    index = next(
        i for i, (c, _ts, text) in enumerate(state["slack"].posts) if c.startswith("D") and "Privately" in text
    )
    dm, root = state["slack"].posts[index][0], f"post-{index + 1}"
    assert (await state["store"].get_thread(state["team"], dm, root)).private_origin is not None
    blocks_before = len(state["slack"].blocks)
    await _handle(state, _msg(state, user, "shorter please", channel=dm, ts="9.0", thread_ts=root, kind="im"))
    assert any(_share_in(b) for b in state["slack"].blocks[blocks_before:])


async def test_an_unanswered_post_is_said_to_be_unconfirmed_and_a_refused_one_not_posted(private):
    state = private
    user, _person, _channel_id = await _go_private(state)
    state["slack"].web.post_error = TimeoutError("read timeout")
    await _act_on(state, SHARE_PRIVATE, _share_button(state), user)
    assert state["slack"].responses[-1]["text"] == SHARE_UNCONFIRMED.format(location=f"#room-{_channel_id.lower()}")
    assert "Nothing was posted" not in state["slack"].responses[-1]["text"]

    user2, _p, _c = await _go_private(state)
    state["slack"].web.post_error = SlackApiError("no", {"ok": False, "error": "not_in_channel"})
    await _act_on(state, SHARE_PRIVATE, _share_button(state), user2)
    assert "Nothing was posted" in state["slack"].responses[-1]["text"]


async def test_files_a_private_turn_produced_are_delivered_to_the_dm_as_the_person(private, monkeypatch):
    import rb2.slack.handler as handler_module

    delivered = []

    async def record(runtime, principal, client, target, files):
        delivered.append((principal.user_id, principal.is_service_account, target.channel_id))
        return []

    monkeypatch.setattr(handler_module, "deliver_files", record)
    state = private
    user, person, channel = await _asked_in_place(state)
    _e, token = _offer(state)
    state["agent"].extra = [CustomEvent(name="files.generated", value={"name": "conf.pdf", "file_id": "f1"})]
    await _act_on(state, ASK_PRIVATELY, token, user)
    assert delivered and all(d == (person.user_id, False, d[2]) and d[2].startswith("D") for d in delivered)
    assert all(d[2] != channel for d in delivered)


def test_shared_note_never_claims_more_than_it_can():
    assert "Not automatically added" in SHARED_NOTE


async def test_switching_private_follow_ups_off_disarms_outstanding_controls(private):
    state = private
    user, _person, _channel_id = await _asked_in_place(state)
    _e, start = _offer(state)
    user2, _p, _c = await _go_private(state)
    share = _share_button(state)
    state["settings"] = replace(state["settings"], private_follow_ups=False)
    state["channel"].settings = state["settings"]
    turns = len(state["agent"].turns)
    await _act_on(state, ASK_PRIVATELY, start, user)
    assert "turned off" in state["slack"].responses[-1]["text"] and len(state["agent"].turns) == turns
    await _act_on(state, SHARE_PRIVATE, share, user2)
    assert "turned off" in state["slack"].responses[-1]["text"] and state["slack"].web.posted == []


async def test_access_that_changes_before_the_private_turn_runs_nothing(private, monkeypatch):
    state = private
    user, person, _channel_id = await _asked_in_place(state)
    _e, token = _offer(state)
    handler = state["handler"]
    real = handler.prepare_private

    async def then_ungranted(*args, **kwargs):
        prepared = await real(*args, **kwargs)
        # Between the DM's set-up and the turn: the person loses the Slack link's scope.
        await state["auth"].update_user_access(person.user_id, roles=["mailer"], disabled=False)
        return prepared

    monkeypatch.setattr(handler, "prepare_private", then_ungranted)
    turns = len(state["agent"].turns)
    await _act_on(state, ASK_PRIVATELY, token, user)
    assert len(state["agent"].turns) == turns
    assert any("doesn't have Slack access" in text for c, _t, text in state["slack"].posts if c.startswith("D"))


async def test_a_stop_in_the_dm_is_the_requesters_and_a_stopped_run_offers_no_share(private):
    import asyncio

    from rb2.slack import SlackUser, StopOutcome

    state = private
    user, _person, _channel_id = await _asked_in_place(state)
    _e, token = _offer(state)
    agent = state["agent"]
    original = agent._gen
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(ctx):
        async for event in original(ctx):
            yield event
            if not started.is_set():
                started.set()
                await release.wait()

    agent._gen = slow
    blocks_before = len(state["slack"].blocks)
    task = asyncio.ensure_future(_act_on(state, ASK_PRIVATELY, token, user))
    await asyncio.wait_for(started.wait(), 5)
    index = next(
        i for i, (c, _ts, text) in enumerate(state["slack"].posts) if c.startswith("D") and "Privately" in text
    )
    thread = ThreadKey(state["team"], state["slack"].posts[index][0], f"post-{index + 1}")
    turns = state["channel"].turns
    assert turns.running(thread), "the private run is the DM thread's active turn"
    assert turns.request_stop(thread, SlackUser(state["team"], f"UCAROL{state['tag']}")) is StopOutcome.NOT_ALLOWED
    assert turns.request_stop(thread, SlackUser(state["team"], user)) is StopOutcome.STOPPED
    release.set()
    await asyncio.wait_for(task, 5)
    agent._gen = original
    assert not any(_share_in(b) for b in state["slack"].blocks[blocks_before:])


async def test_the_private_conversation_is_unreadable_to_the_location_and_to_anyone_else(private):
    state = private
    user, person, _channel_id = await _go_private(state)
    private_turn = state["agent"].turns[-1]
    location = next(t["principal"] for t in state["agent"].turns if t["principal"].is_service_account)
    _bob, bob = await _linked_person(state, "bob")
    conversation = private_turn["conversation_id"]
    runtime = state["runtime"]
    for other in (location, bob):
        assert await runtime.read_conversation(other, conversation) is None
        assert await runtime.conversation_activity(other, conversation) is None  # the polled "live" read
        assert await runtime.read_conversation_usage(other, conversation) is None
        listed = await runtime.list_conversations(other)
        assert conversation not in {row["conversation_id"] for row in listed.get("conversations", [])}
    assert await runtime.conversation_activity(person, conversation) is not None


@pytest.mark.parametrize("when", ["offer", "share"])
async def test_a_place_whose_account_was_replaced_takes_nothing(private, when):
    state = private
    user, _person, channel = await _asked_in_place(state)
    _e, start = _offer(state)
    if when == "share":
        state["agent"].extra = [TextMessageContentEvent(message_id="x", delta=f" {SECRET}")]
        await _act_on(state, ASK_PRIVATELY, start, user)
        state["agent"].extra = []
    # The location's account is removed and the channel enabled again: a new account for the same channel.
    old = await state["runtime"].location_account("slack-location", f"{state['team']}:{channel}")
    await state["auth"].delete_user(old.user_id)
    await _enable(state, channel)
    turns = len(state["agent"].turns)
    if when == "offer":
        await _act_on(state, ASK_PRIVATELY, start, user)
        assert len(state["agent"].turns) == turns
    else:
        await _act_on(state, SHARE_PRIVATE, _share_button(state), user)
        assert state["slack"].web.posted == []


async def test_an_interrupted_private_run_resumed_in_the_dm_still_offers_share(private):
    from rb2.slack.interactions import CONFIRM_TOOL

    state = private
    user, _person, _channel_id = await _asked_in_place(state)
    _e, start = _offer(state)
    state["agent"].interrupt_next = True
    await _act_on(state, ASK_PRIVATELY, start, user)
    state["agent"].interrupt_next = False
    assert _share_button(state) is None  # stopped for a confirmation: nothing complete to share yet
    confirm = state["slack"].buttons()[CONFIRM_TOOL]
    blocks_before = len(state["slack"].blocks)
    payload = {"user": {"id": user}, "response_url": "https://hooks.slack.com/actions/x"}
    await state["handler"].resume(
        state["runtime"], state["store"], state["slack"], state["settings"], payload, {"value": confirm}, approved=True
    )
    assert state["agent"].turns[-1]["resume"] and not state["agent"].turns[-1]["principal"].is_service_account
    assert any(_share_in(b) for b in state["slack"].blocks[blocks_before:])
