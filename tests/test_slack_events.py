"""The inbound side of the Slack channel, framework-free: which events are a person's message to the
bot, and which are noise the bot must never answer (itself, an edit, a channel conversation it was
not named in, another workspace)."""

from __future__ import annotations

import hashlib
import hmac
import time

import pytest
from rb2.slack.events import HomeTabOpened, InboundMessage, SlackFile, inbound_message, verify_signature

TEAM = "T-test"
BOT = "UBOT"


def _envelope(event: dict, *, team: str = TEAM, kind: str = "event_callback") -> dict:
    return {"type": kind, "team_id": team, "event_id": "Ev1", "event": event}


def _message(**overrides) -> dict:
    base = {"type": "message", "channel": "D1", "channel_type": "im", "user": "U1", "ts": "1.000", "text": "hello"}
    return {**base, **overrides}


def test_a_direct_message_is_a_message_that_starts_its_own_thread():
    msg = inbound_message(_envelope(_message()), team_id=TEAM, bot_user_id=BOT)
    assert msg == InboundMessage(
        team_id=TEAM,
        channel_id="D1",
        channel_type="im",
        user_id="U1",
        ts="1.000",
        thread_ts="1.000",
        text="hello",
        is_mention=False,
    )
    assert msg.is_direct and msg.starts_thread


def test_a_mention_in_a_channel_is_stripped_of_the_bots_handle_only():
    event = _message(type="app_mention", channel="C1", channel_type="channel", text=f"<@{BOT}> ask <@U2|dave> hi ")
    msg = inbound_message(_envelope(event), team_id=TEAM, bot_user_id=BOT)
    assert msg is not None
    assert msg.is_mention
    assert msg.text == "ask <@U2|dave> hi"


def test_a_reply_inside_a_thread_passes_without_a_mention_but_a_top_level_channel_message_does_not():
    top_level = _message(channel="C1", channel_type="channel", text="talking among ourselves")
    assert inbound_message(_envelope(top_level), team_id=TEAM, bot_user_id=BOT) is None

    reply = _message(channel="C1", channel_type="channel", ts="2.000", thread_ts="1.000", text="and you?")
    msg = inbound_message(_envelope(reply), team_id=TEAM, bot_user_id=BOT)
    assert msg is not None
    assert (msg.thread_ts, msg.ts, msg.is_mention, msg.starts_thread) == ("1.000", "2.000", False, False)


@pytest.mark.parametrize(
    ("text", "others"), [(f"<@{BOT}> hi", False), (f"<@{BOT}> ask <@U2|dave>", True), ("<@U2> hi", True)]
)
def test_a_message_naming_someone_other_than_the_bot_says_so(text: str, others: bool):
    reply = _message(channel="C1", channel_type="channel", ts="2.000", thread_ts="1.000", text=text)
    msg = inbound_message(_envelope(reply), team_id=TEAM, bot_user_id=BOT)
    assert msg is not None and msg.mentions_others is others


def test_noise_is_none():
    cases = {
        "other workspace": _envelope(_message(), team="T-other"),
        "slack connect guest": _envelope(_message(user_team="T-other")),
        "not an event callback": _envelope(_message(), kind="url_verification"),
        "not a message": _envelope({**_message(), "type": "reaction_added"}),
        "an edit": _envelope(_message(subtype="message_changed")),
        "a bot post": _envelope(_message(bot_id="B1")),
        "the bot itself": _envelope(_message(user=BOT)),
        "no user": _envelope({k: v for k, v in _message().items() if k != "user"}),
        "empty once the mention is gone": _envelope(
            _message(type="app_mention", channel_type="channel", text=f"<@{BOT}>  ")
        ),
    }
    for label, envelope in cases.items():
        assert inbound_message(envelope, team_id=TEAM, bot_user_id=BOT) is None, label


def test_before_the_bot_knows_its_own_id_an_app_mention_still_counts_as_one():
    event = _message(type="app_mention", channel="C1", channel_type="channel", text=f"<@{BOT}> hi")
    msg = inbound_message(_envelope(event), team_id=TEAM, bot_user_id=None)
    assert msg is not None and msg.is_mention
    assert msg.text == f"<@{BOT}> hi"  # nothing to strip against yet


def _sign(secret: str, body: bytes, timestamp: str) -> str:
    return "v0=" + hmac.new(secret.encode(), f"v0:{timestamp}:".encode() + body, hashlib.sha256).hexdigest()


def test_signature_verification_follows_slacks_v0_scheme_and_replay_window():
    secret, body, now = "s3cret", b'{"type":"x"}', str(int(time.time()))
    assert verify_signature(secret, body, now, _sign(secret, body, now))
    assert not verify_signature(secret, body, now, _sign("other", body, now))
    assert not verify_signature(secret, body + b" ", now, _sign(secret, body, now))
    stale = str(int(time.time()) - 6 * 60)
    assert not verify_signature(secret, body, stale, _sign(secret, body, stale))
    assert not verify_signature(secret, body, None, None)


def test_a_message_with_files_passes_with_the_flag_and_may_carry_no_text():
    with_text = inbound_message(
        _envelope(_message(subtype="file_share", text="see the plan", files=[{"id": "F1"}])),
        team_id=TEAM,
        bot_user_id=BOT,
    )
    assert with_text is not None and with_text.has_files and with_text.text == "see the plan"
    files_only = inbound_message(
        _envelope(_message(subtype="file_share", text="", files=[{"id": "F1"}])), team_id=TEAM, bot_user_id=BOT
    )
    assert files_only is not None and files_only.has_files and files_only.text == ""
    plain = inbound_message(_envelope(_message()), team_id=TEAM, bot_user_id=BOT)
    assert plain is not None and not plain.has_files


def test_a_files_description_is_kept_for_the_download():
    raw = {
        "id": "F1",
        "name": "plan.pdf",
        "mimetype": "application/pdf",
        "size": 1234,
        "mode": "hosted",
        "url_private_download": "https://files.slack.com/files-pri/T/F1/download/plan.pdf",
    }
    msg = inbound_message(_envelope(_message(subtype="file_share", files=[raw])), team_id=TEAM, bot_user_id=BOT)
    assert msg is not None
    assert msg.files == (SlackFile("F1", "plan.pdf", "application/pdf", 1234, "hosted", raw["url_private_download"]),)


def test_a_non_numeric_timestamp_is_an_unsigned_request_not_an_error():
    secret, body = "s3cret", b'{"type":"x"}'
    assert verify_signature(secret, body, "not-a-number", _sign(secret, body, "not-a-number")) is False
    assert verify_signature(secret, body, "", "v0=abc") is False


# --- the native agent experience --------------------------------------------------------------------


def test_what_the_person_is_viewing_is_data_and_never_changes_where_the_turn_is() -> None:
    from rb2.slack.events import ContextEntity, ViewedContext

    context = {
        "entities": [
            {
                "type": "slack#/types/message_context",
                "value": {"channel_id": "C9", "message_ts": "5.0"},
                "team_id": TEAM,
            },
            {"type": "slack#/types/channel_id", "value": "C9", "team_id": TEAM},
            {"type": "slack#/types/channel_id", "value": "C-theirs", "team_id": "T-elsewhere"},
            {"type": "slack#/types/channel_id", "value": 7},
            "junk",
        ]
    }
    msg = inbound_message(_envelope(_message(app_context=context)), team_id=TEAM, bot_user_id=BOT)
    assert msg is not None
    # Still the DM it was written in, one-to-one, whatever channel was open beside it.
    assert (msg.channel_id, msg.is_one_to_one) == ("D1", True)
    assert msg.viewing == ViewedContext(
        (
            ContextEntity("slack#/types/message_context", {"channel_id": "C9", "message_ts": "5.0"}, TEAM),
            ContextEntity("slack#/types/channel_id", "C9", TEAM),
        )
    )
    assert msg.viewing.as_forwarded()[1] == {"type": "channel_id", "value": "C9", "team_id": TEAM}
    # Nothing of this workspace in view: no context at all.
    other = {"entities": [{"type": "slack#/types/channel_id", "value": "C-x", "team_id": "T-elsewhere"}]}
    assert inbound_message(_envelope(_message(app_context=other)), team_id=TEAM, bot_user_id=BOT).viewing is None


def test_a_group_dm_is_direct_but_not_one_to_one_and_every_location_is_workspace_qualified() -> None:
    from rb2.slack.events import SlackUser, ThreadKey

    group = inbound_message(_envelope(_message(channel="G1", channel_type="mpim")), team_id=TEAM, bot_user_id=BOT)
    assert group.is_direct and group.is_group_dm and not group.is_one_to_one
    assert group.thread_key == ThreadKey(TEAM, "G1", "1.000") and group.sender == SlackUser(TEAM, "U1")


def _stop(**overrides) -> dict:
    event = {
        "type": "agent_session_stopped",
        "channel": "D1",
        "user": "U1",
        "thread_ts": "1.000",
        "event_ts": "3.000",
        "streaming_message_ts": ["2.000"],
    }
    return {**event, **overrides}


def test_a_stop_names_its_thread_its_person_and_the_streams_slack_already_stopped() -> None:
    from rb2.slack.events import SessionStopped, SlackUser, ThreadKey, session_event

    stop = session_event(_envelope(_stop()), team_id=TEAM)
    assert stop == SessionStopped(
        thread=ThreadKey(TEAM, "D1", "1.000"), by=SlackUser(TEAM, "U1"), streaming_ts=("2.000",), event_id="Ev1"
    )
    # No stream open: still a stop.
    assert session_event(_envelope(_stop(streaming_message_ts=[])), team_id=TEAM).streaming_ts == ()


def test_session_events_from_elsewhere_or_without_their_location_are_nothing() -> None:
    from rb2.slack.events import session_event

    assert session_event(_envelope(_stop(), team="T-elsewhere"), team_id=TEAM) is None
    assert session_event(_envelope(_stop(thread_ts=None)), team_id=TEAM) is None
    assert session_event(_envelope(_stop(user=None)), team_id=TEAM) is None
    assert session_event(_envelope(_stop(), kind="url_verification"), team_id=TEAM) is None
    assert session_event(_envelope(_message()), team_id=TEAM) is None  # a message is not one
    assert session_event(_envelope({"type": "app_context_changed", "context": {}}), team_id=TEAM) is None


def test_a_rename_and_the_messages_tab_opening_are_read() -> None:
    from rb2.slack.events import MessagesTabOpened, SessionTitleChanged, session_event

    renamed = session_event(
        _envelope(
            {"type": "agent_session_title_changed", "channel": "C1", "user": "U2", "thread_ts": "1.0", "title": "New"}
        ),
        team_id=TEAM,
    )
    assert isinstance(renamed, SessionTitleChanged) and (renamed.title, renamed.previous) == ("New", None)
    opened = session_event(
        _envelope({"type": "app_home_opened", "channel": "D1", "user": "U1", "tab": "messages"}), team_id=TEAM
    )
    assert isinstance(opened, MessagesTabOpened) and opened.channel_id == "D1"
    home = {"type": "app_home_opened", "channel": "D1", "user": "U1", "tab": "home"}
    # The Home tab is published for whoever opened it.
    opened_home = session_event(_envelope(home), team_id=TEAM)
    assert isinstance(opened_home, HomeTabOpened) and opened_home.user.user_id == "U1"
