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

import asyncio
import logging
from dataclasses import replace

import pytest
from ag_ui.core import CustomEvent, RunErrorEvent, TextMessageContentEvent
from rb2.slack import SlackChannel
from rb2.slack.interactions import DELETE_ANSWER, MEMORY_SAVED
from rb2.slack.private import (
    ALWAYS_PRIVATELY,
    ASK_EVERY_TIME,
    ASK_PRIVATELY,
    KEEP_PRIVATE,
    PERSONAL_ACCESS_EVENT,
    PRIVATE_FAILED,
    SHARE_PRIVATE,
    SHARE_UNCONFIRMED,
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

    async def users_conversations(self, *, user, types, exclude_archived, limit, cursor=None) -> dict:
        return {"ok": True, "channels": [{"id": c} for c in self.member_of.get(user, [])], "response_metadata": {}}

    async def chat_postMessage(self, **kwargs) -> dict:
        if self.post_error is not None:
            raise self.post_error
        self.posted.append(kwargs)
        return {"ok": True, "ts": f"shared-{len(self.posted)}"}

    async def conversations_info(self, *, channel: str) -> dict:
        return {"ok": True, "channel": {"is_channel": True, "name": channel.lower()}}

    async def views_publish(self, *, user_id: str, view: dict) -> dict:
        self.home = (user_id, view)
        return {"ok": True}


@pytest.fixture
def private(world):
    world["settings"] = replace(world["settings"], private_follow_ups=True)
    slack = AutoSlack()
    slack.web = PrivateWeb()
    world["slack"] = slack
    world["channel"] = SlackChannel(world["settings"], client_factory=lambda tokens: slack)
    world["channel"]._default_handler = world["handler"]
    return world


NEED = "Your hotel confirmation is in your own email."


async def _asked_in_place(state, *, linked: bool = True, needs: bool = True):
    user, person = await _linked_person(state, "alice") if linked else (f"UNOBODY{state['tag']}", None)
    channel = _channel(state, "TRV")
    await _enable(state, channel)
    state["slack"].web.member_of[user] = [channel]
    # The location's turn says it needs the asker's own access (ADR 0227) — or, with `needs=False`, doesn't.
    state["agent"].extra = [CustomEvent(name=PERSONAL_ACCESS_EVENT, value={"reason": NEED})] if needs else []
    await _handle(state, _msg(state, user, "did my hotel confirmation come?", channel=channel, ts="1.0"))
    state["agent"].extra = []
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


def _review(state) -> dict | None:
    """The private answer's review, shown to its asker alone in the thread."""
    for ephemeral in reversed(state["slack"].ephemerals):
        if _share_in(ephemeral["blocks"]):
            return ephemeral
    return None


def _share_button(state, action_id: str = SHARE_PRIVATE) -> str | None:
    for blocks in reversed([e["blocks"] for e in state["slack"].ephemerals] + state["slack"].blocks):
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


async def test_an_answer_that_needed_nothing_of_the_asker_offers_nothing(private):
    await _asked_in_place(private, needs=False)
    assert _offer(private) == (None, None)


async def test_the_offer_says_what_the_turn_needed_and_a_missing_connection_is_offered_too(private):
    await _asked_in_place(private)
    ephemeral, _token = _offer(private)
    assert NEED in ephemeral["blocks"][0]["text"]["text"]
    private["slack"].ephemerals.clear()
    private["agent"].extra = [
        CustomEvent(name="connections.required", value={"connection_id": "gmail", "display_name": "Gmail"})
    ]
    user, _person = await _linked_person(private, "bob")
    channel = _channel(private, "TRV")
    await _handle(private, _msg(private, user, "anything from the hotel?", channel=channel, ts="2.0"))
    private["agent"].extra = []
    ephemeral, _token = _offer(private)
    assert "Gmail" in ephemeral["blocks"][0]["text"]["text"]
    assert "Personal accounts aren't used" not in str(private["slack"].streams) + str(private["slack"].posts)
    assert "Gmail" in str(private["slack"].streams) + str(private["slack"].posts)


async def test_the_answer_is_shown_to_the_asker_alone_in_the_thread_and_shares_once(private):
    state = private
    user, _person, channel = await _go_private(state)
    review = _review(state)
    assert review["user"] == user and review["channel"] == channel and review["thread_ts"] == "1.0"
    started = [r for r in state["slack"].responses if "Working on it" in r["text"]]
    assert started and state["slack"].responses.index(started[0]) < len(state["slack"].responses) - 1
    # "Working on it…" goes once the answer is shown; the location answer's Delete button stays.
    kept = [
        r for r in state["slack"].responses if r["text"] == "Delete answer" and DELETE_ANSWER in str(r.get("blocks"))
    ]
    assert kept and "Working on it" not in str(kept[-1]["blocks"]) and DELETE_ANSWER in str(started[0]["blocks"])
    assert "Working on it" in str(started[0]["blocks"]) and DELETE_ANSWER in str(started[0]["blocks"])
    assert SECRET in str(review["blocks"])
    token = _share_button(state)
    await _act_on(state, SHARE_PRIVATE, token, user)
    await _act_on(state, SHARE_PRIVATE, token, user)
    assert len(state["slack"].web.posted) == 1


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
    assert SECRET not in str(state["slack"].streams) + str(state["slack"].posts)  # nothing posted anywhere
    assert SECRET in str(_review(state)["blocks"])  # only shown to her
    location_replay = await state["runtime"].read_conversation(
        location_turn["principal"], location_turn["conversation_id"]
    )
    assert SECRET not in str(location_replay)
    assert await state["runtime"].read_conversation(location_turn["principal"], private_turn["conversation_id"]) is None
    assert SECRET not in caplog.text and "alice's mail" not in caplog.text


async def test_sharing_posts_exactly_the_reviewed_answer_with_parsing_off(private):
    state = private
    user, person, channel = await _go_private(state)
    token = _share_button(state)
    shown = _review(state)["blocks"][1:-1]  # between the prompt and the buttons
    assert SECRET in str(shown)
    await _act_on(state, SHARE_PRIVATE, token, user)
    (posted,) = state["slack"].web.posted
    assert posted["channel"] == channel and posted["thread_ts"] == "1.0"
    assert posted["blocks"][:-1] == shown
    assert posted["blocks"][-1]["elements"][0]["text"] == f"Shared by <@{user}>"
    assert state["slack"].responses[-1].get("deleted")  # the review goes once shared
    assert (posted["parse"], posted["unfurl_links"], posted["unfurl_media"], posted["link_names"]) == (
        "none",
        False,
        False,
        False,
    )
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
    kept = state["slack"].responses[-1]
    assert SECRET in str(kept["blocks"]) and SHARE_PRIVATE not in str(kept["blocks"])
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
    await _act_on(state, ASK_PRIVATELY, token, user)
    assert _review(state) is None
    assert any(PRIVATE_FAILED in e["text"] for e in state["slack"].ephemerals)


def _share_in(blocks) -> bool:
    return any(
        element["action_id"] == SHARE_PRIVATE
        for block in blocks or []
        if block.get("type") == "actions"
        for element in block["elements"]
    )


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
    assert any("doesn't have Slack access" in e["text"] for e in state["slack"].ephemerals)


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


async def test_a_private_action_is_confirmed_in_the_thread_and_runs_as_the_person_unseen(private):
    from rb2.slack.interactions import CONFIRM_TOOL

    state = private
    user, person, channel = await _asked_in_place(state)
    _e, start = _offer(state)
    state["agent"].interrupt_next = True
    await _act_on(state, ASK_PRIVATELY, start, user)
    state["agent"].interrupt_next = False
    assert _review(state) is None  # nothing to share: it waits for the person's decision
    (card,) = [e for e in state["slack"].ephemerals if CONFIRM_TOOL in str(e["blocks"])]
    assert card["user"] == user and card["channel"] == channel and card["thread_ts"] == "1.0"
    confirm = next(
        el["value"]
        for b in card["blocks"]
        if b["type"] == "actions"
        for el in b["elements"]
        if el["action_id"] == CONFIRM_TOOL
    )
    posts_before, streams_before = len(state["slack"].posts), len(state["slack"].streams)
    payload = {
        "user": {"id": user},
        "team": {"id": state["team"]},
        "response_url": "https://hooks.slack.com/actions/x",
    }
    await state["channel"]._act(state["runtime"], payload, {"action_id": CONFIRM_TOOL, "value": confirm})
    resumed = state["agent"].turns[-1]
    assert resumed["resume"] and resumed["principal"].user_id == person.user_id
    assert not resumed["principal"].is_service_account
    # Nothing was posted or streamed anywhere; what it did is said to the person alone.
    assert (len(state["slack"].posts), len(state["slack"].streams)) == (posts_before, streams_before)
    assert state["slack"].ephemerals[-1]["user"] == user and state["slack"].ephemerals[-1]["thread_ts"] == "1.0"


async def test_always_allow_starts_later_requests_unasked_and_still_holds_them_for_review(private):
    state = private
    state["channel"]._message_handler()  # the channel's own handler: it starts remembered turns
    user, person, channel = await _asked_in_place(state)
    _ephemeral, token = _offer(state)
    await _act_on(state, ALWAYS_PRIVATELY, token, user)
    assert await state["store"].always_allows(person.tenant_key, person.user_id)
    first = len(state["agent"].turns)

    state["slack"].ephemerals.clear()
    state["agent"].extra = [CustomEvent(name=PERSONAL_ACCESS_EVENT, value={"reason": NEED})]
    await _handle(state, _msg(state, user, "and the second hotel?", channel=channel, ts="2.0"))
    state["agent"].extra = []
    await asyncio.gather(*list(state["channel"]._inflight))

    assert _offer(state) == (None, None)  # not asked again
    private_turn = state["agent"].turns[-1]
    assert len(state["agent"].turns) == first + 2 and private_turn["principal"].user_id == person.user_id
    assert any("as you chose" in str(e["blocks"]) for e in state["slack"].ephemerals)
    assert state["slack"].web.posted == []  # held for review: nothing posted to the thread


async def test_ask_me_every_time_in_the_home_tab_drops_the_choice(private):
    state = private
    user, person, _channel = await _asked_in_place(state)
    await state["store"].set_always_allow(person.tenant_key, person.user_id, allow=True)
    await _act_on(state, ASK_EVERY_TIME, "", user)
    assert not await state["store"].always_allows(person.tenant_key, person.user_id)
    assert state["slack"].web.home[0] == user


async def test_the_private_turn_is_its_own_active_turn_and_not_the_locations(private, monkeypatch):
    from rb2.slack import current_turn

    seen = []
    real = private["handler"].run_private

    async def capture(*args, **kwargs):
        seen.append(current_turn())
        await real(*args, **kwargs)

    monkeypatch.setattr(private["handler"], "run_private", capture)
    user, _person, channel = await _go_private(private)
    (active,) = seen
    assert active is not None and not active.shared
    assert active.thread.channel_id == channel and active.thread.thread_ts != "1.0"
    assert active.requester.user_id == user


async def test_an_unlinked_asker_is_told_privately_how_to_let_me_use_their_access(private):
    state = private
    user, _person, channel = await _asked_in_place(state, linked=False)
    assert _offer(state) == (None, None)
    (guidance,) = [e for e in state["slack"].ephemerals if "connect your Slack account" in str(e["blocks"])]
    assert guidance["user"] == user and guidance["channel"] == channel
    assert NEED in str(guidance["blocks"])
    assert any(el.get("url") for b in guidance["blocks"] for el in b.get("elements", []))


async def test_the_offer_and_delete_answer_are_one_message(private):
    state = private
    await _asked_in_place(state)
    ephemeral, _token = _offer(state)
    ids = [el["action_id"] for b in ephemeral["blocks"] if b["type"] == "actions" for el in b["elements"]]
    assert ASK_PRIVATELY in ids and "ragbits_slack_delete_answer" in ids
    assert len([e for e in state["slack"].ephemerals if e["channel"] == ephemeral["channel"]]) == 1


async def test_what_the_private_turns_memory_kept_is_told_to_the_asker_alone(private):
    state = private
    user, _person, channel = await _asked_in_place(state)
    _ephemeral, token = _offer(state)
    state["agent"].extra = [
        TextMessageContentEvent(message_id="x", delta=f" {SECRET}"),
        CustomEvent(name="memory.saved", value={"summary": "stays in the Hilton"}),
    ]
    await _act_on(state, ASK_PRIVATELY, token, user)
    state["agent"].extra = []
    (note,) = [e for e in state["slack"].ephemerals if e["text"] == MEMORY_SAVED]
    assert (note["user"], note["channel"], note["thread_ts"]) == (user, channel, "1.0")
    assert "stays in the Hilton" in str(note["blocks"]) and state["slack"].web.posted == []
