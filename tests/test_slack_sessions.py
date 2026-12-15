"""Agent sessions and the native Stop, on fakes — no Slack, no runtime.

What is pinned: a session is created ``processing`` with its title and initiator, settles ``active``
(``suspended`` while it waits on the person) and is never left ``processing`` by any exit; where the
native methods are not offered the legacy status line stands in, and the channel remembers that for
a while; a Slack call that fails or hangs never reaches the turn. A Stop is matched to the work in
its own workspace-qualified thread only, is held to the stop policy, and cancels the work — the
bound turn handle, or the handler's task — while a shutdown's cancellation still propagates.
"""

from __future__ import annotations

import asyncio

import pytest
from rb2.slack.client import SlackApiUnsupported, SlackCallFailed, session_title_text
from rb2.slack.events import SlackUser, ThreadKey
from rb2.slack.sessions import (
    THINKING,
    ActiveTurns,
    AgentSession,
    SessionSupport,
    StopOutcome,
    current_turn,
    participants_in_shared_spaces,
    run_cancellable,
    session_title,
)

TEAM = "T-sessions"
THREAD = ThreadKey(TEAM, "C1", "100.000")
ASKER = SlackUser(TEAM, "U-asker")
OTHER = SlackUser(TEAM, "U-other")


class LegacyClient:
    """A client with the legacy status line only — no ``AgentClient`` methods."""

    def __init__(self) -> None:
        self.statuses: list[str] = []

    async def set_status(self, *, channel, thread_ts, status) -> None:
        self.statuses.append(status)


class AgentFake(LegacyClient):
    """Implements ``AgentClient``; ``fail`` makes ``set_session_status`` raise it, ``hang`` never return."""

    def __init__(self, *, fail: Exception | None = None, hang: bool = False) -> None:
        super().__init__()
        self.sessions: list[dict] = []
        self.renamed: list[str] = []
        self.fail, self.hang = fail, hang

    async def set_session_status(self, *, channel, thread_ts, status, title=None, initiator_user_id=None):
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail is not None:
            raise self.fail
        self.sessions.append({"status": status, "title": title, "initiator": initiator_user_id})
        return status

    async def rename_session(self, *, channel, thread_ts, title) -> None:
        self.renamed.append(title)

    async def set_suggested_prompts(self, *, channel, prompts, title=None, thread_ts=None) -> None: ...

    async def open_stream(self, **kwargs) -> str:
        return "9.000"

    async def append_chunks(self, **kwargs) -> None: ...

    async def close_stream(self, **kwargs) -> None: ...

    async def update_message(self, **kwargs) -> None: ...


class Handle:
    def __init__(self) -> None:
        self.cancelled = 0

    def cancel(self) -> None:
        self.cancelled += 1


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def session(client, *, support: SessionSupport | None = None, **kwargs) -> AgentSession:
    return AgentSession(client, THREAD, support=support or SessionSupport(), **kwargs)


# --- the lifecycle ----------------------------------------------------------------------------------


async def test_a_session_is_created_processing_with_its_title_and_initiator_and_settles_active() -> None:
    client = AgentFake()
    s = session(client, initiator="U-asker", title="Trip to Lisbon")
    await s.processing()
    await s.progress("is using search…")  # native sessions take no custom text
    await s.processing()
    await s.settle()
    await s.aclose()
    assert client.sessions == [
        {"status": "processing", "title": "Trip to Lisbon", "initiator": "U-asker"},
        {"status": "processing", "title": None, "initiator": None},
        {"status": "active", "title": None, "initiator": None},
    ]
    assert client.statuses == []


async def test_a_turn_waiting_on_the_person_is_suspended() -> None:
    client = AgentFake()
    s = session(client)
    await s.processing()
    await s.settle("suspended")
    await s.aclose()
    assert [c["status"] for c in client.sessions] == ["processing", "suspended"]


async def test_no_exit_leaves_a_session_processing() -> None:
    client = AgentFake()
    s = session(client)
    await s.processing()
    await s.aclose()
    assert [c["status"] for c in client.sessions] == ["processing", "active"]


async def test_a_session_this_turn_never_started_is_not_touched_on_close() -> None:
    client = AgentFake()
    await session(client).aclose()
    assert client.sessions == [] and client.statuses == []


async def test_not_offered_falls_back_to_the_legacy_line_and_is_remembered_for_a_while() -> None:
    clock = Clock()
    support = SessionSupport(retry_after_s=60, clock=clock)
    client = AgentFake(fail=SlackApiUnsupported("agents.sessions.setStatus: feature_disabled"))
    first = session(client, support=support)
    await first.processing()
    await first.progress("is using lookup…")
    await first.settle()
    assert client.statuses == [THINKING, "is using lookup…", ""]
    assert support.state.startswith("legacy")

    # The next session does not ask again while the refusal is fresh…
    client.fail = None
    await session(client, support=support).processing()
    assert client.sessions == [] and client.statuses[-1] == THINKING
    # …and does once it is stale.
    clock.now = 61
    await session(client, support=support).processing()
    assert [c["status"] for c in client.sessions] == ["processing"]
    assert support.state == "native"


async def test_a_transient_refusal_neither_falls_back_nor_reaches_the_turn() -> None:
    support = SessionSupport()
    client = AgentFake(fail=SlackCallFailed("ratelimited"))
    s = session(client, support=support)
    await s.processing()
    await s.settle()
    assert support.state == "native" and client.statuses == []


async def test_a_client_without_the_native_methods_uses_the_legacy_line() -> None:
    client = LegacyClient()
    s = session(client)
    await s.processing()
    await s.progress("is using lookup…")
    await s.settle("suspended")  # the legacy line has no "suspended": cleared
    assert client.statuses == [THINKING, "is using lookup…", ""]


async def test_a_hung_slack_call_is_abandoned() -> None:
    s = session(AgentFake(hang=True), call_timeout_s=0.05)
    await asyncio.wait_for(s.processing(), 1)
    await asyncio.wait_for(s.settle(), 1)


async def test_a_long_turn_keeps_its_session_processing_and_stops_when_it_settles() -> None:
    client = AgentFake()
    s = session(client, refresh_s=0.01)
    await s.processing()
    await asyncio.sleep(0.06)
    await s.settle()
    sent = len(client.sessions)
    await asyncio.sleep(0.03)
    assert len(client.sessions) == sent  # nothing after it settled
    statuses = [c["status"] for c in client.sessions]
    assert statuses[-1] == "active" and statuses.count("processing") >= 3


class BeatInFlight(AgentFake):
    """Holds the next session call in flight, once ``hold`` is set, until it is cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.hold = False
        self.held = asyncio.Event()

    async def set_session_status(self, **kwargs):
        if self.hold:
            self.hold = False
            self.held.set()
            await asyncio.sleep(3600)
        return await super().set_session_status(**kwargs)


async def test_a_heartbeat_that_outlives_its_cancel_still_stops_when_the_session_settles(monkeypatch) -> None:
    # On Python 3.10 asyncio.wait_for returns the call's result when the cancel lands just as the
    # call finishes, and the cancel is lost. Emulated here, so the test does not depend on timing.
    async def losing_wait_for(call, timeout):
        try:
            return await call
        except asyncio.CancelledError:
            return None

    monkeypatch.setattr(asyncio, "wait_for", losing_wait_for)
    client = BeatInFlight()
    s = session(client, refresh_s=0.01)
    await s.processing()
    client.hold = True
    await client.held.wait()  # a beat is inside its Slack call
    settling = asyncio.ensure_future(s.settle())
    done, _ = await asyncio.wait({settling}, timeout=2)
    assert done, "settle waited on a heartbeat that outlived its cancel"
    assert client.sessions[-1]["status"] == "active"


async def test_rename_is_native_only() -> None:
    native, legacy = AgentFake(), LegacyClient()
    await session(native).rename("  Bora Bora prep ")
    await session(legacy).rename("Bora Bora prep")
    assert native.renamed == ["Bora Bora prep"] and legacy.statuses == []


# --- the active turns and the stop ------------------------------------------------------------------


async def test_a_turn_is_current_while_it_runs_and_gone_after() -> None:
    turns = ActiveTurns()
    async with turns.track(THREAD, ASKER, AgentFake()) as turn:
        assert current_turn() is turn and turns.running(THREAD) == (turn,)
        seen_by_child = await asyncio.ensure_future(_current())
        assert seen_by_child is turn
    assert current_turn() is None and turns.running(THREAD) == () and len(turns) == 0


async def _current():
    return current_turn()


async def test_the_requester_stops_the_bound_turn() -> None:
    turns = ActiveTurns()
    handle = Handle()
    async with turns.track(THREAD, ASKER, AgentFake()) as turn:
        assert turn.bind(handle)
        assert turns.request_stop(THREAD, ASKER, streaming_ts=("9.000",)) is StopOutcome.STOPPED
        assert turns.request_stop(THREAD, ASKER) is StopOutcome.STOPPED  # a redelivery changes nothing
        assert handle.cancelled == 1 and turn.stopped and turn.stop.by == ASKER
        assert turn.stream_stopped("9.000") and not turn.stream_stopped("8.000")


async def test_someone_else_cannot_stop_it_by_default() -> None:
    turns = ActiveTurns()
    handle = Handle()
    async with turns.track(THREAD, ASKER, AgentFake()) as turn:
        turn.shared = True
        turn.bind(handle)
        assert turns.request_stop(THREAD, OTHER) is StopOutcome.NOT_ALLOWED
        assert handle.cancelled == 0 and not turn.stopped


async def test_a_shared_space_policy_lets_its_participants_stop() -> None:
    turns = ActiveTurns(policy=participants_in_shared_spaces)
    async with turns.track(THREAD, ASKER, AgentFake()) as turn:
        assert turns.request_stop(THREAD, OTHER) is StopOutcome.NOT_ALLOWED  # a 1:1 DM is not shared
        turn.shared = True
        assert turns.request_stop(THREAD, SlackUser("T-elsewhere", "U-other")) is StopOutcome.NOT_ALLOWED
        assert turns.request_stop(THREAD, OTHER) is StopOutcome.STOPPED


async def test_a_failing_policy_refuses_the_stop() -> None:
    def broken(turn, by):
        raise RuntimeError("boom")

    turns = ActiveTurns(policy=broken)
    async with turns.track(THREAD, ASKER, AgentFake()):
        assert turns.request_stop(THREAD, ASKER) is StopOutcome.NOT_ALLOWED


async def test_a_stop_reaches_only_its_own_workspace_qualified_thread() -> None:
    turns = ActiveTurns()
    elsewhere = ThreadKey("T-elsewhere", THREAD.channel_id, THREAD.thread_ts)
    other_thread = ThreadKey(TEAM, THREAD.channel_id, "200.000")
    a, b = Handle(), Handle()
    async with turns.track(THREAD, ASKER, AgentFake()) as first, turns.track(other_thread, ASKER, AgentFake()) as two:
        first.bind(a)
        two.bind(b)
        assert turns.request_stop(elsewhere, SlackUser("T-elsewhere", ASKER.user_id)) is StopOutcome.NOTHING_RUNNING
        assert turns.request_stop(THREAD, ASKER) is StopOutcome.STOPPED
        assert (a.cancelled, b.cancelled) == (1, 0) and not two.stopped


async def test_a_stop_before_the_turn_starts_cancels_it_as_soon_as_it_is_bound() -> None:
    turns = ActiveTurns()
    async with turns.track(THREAD, ASKER, AgentFake()) as turn:
        turns.request_stop(THREAD, ASKER)
        handle = Handle()
        assert turn.bind(handle) is False and handle.cancelled == 1


async def test_every_turn_of_the_thread_is_stopped() -> None:
    turns = ActiveTurns()
    a, b = Handle(), Handle()
    async with turns.track(THREAD, ASKER, AgentFake()) as one, turns.track(THREAD, ASKER, AgentFake()) as two:
        one.bind(a)
        two.bind(b)
        assert turns.request_stop(THREAD, ASKER) is StopOutcome.STOPPED
        assert (a.cancelled, b.cancelled) == (1, 1)
    assert turns.running(THREAD) == ()


async def test_a_stopped_session_does_not_go_back_to_processing_and_waits_on_nobody() -> None:
    turns = ActiveTurns()
    client = AgentFake()
    async with turns.track(THREAD, ASKER, client) as turn:
        await turn.session.processing()
        turns.request_stop(THREAD, ASKER)
        await turn.session.processing()
        await turn.session.progress("is using lookup…")
        await turn.session.settle("suspended")
    assert [c["status"] for c in client.sessions] == ["processing", "active"]


async def test_a_stop_cancels_the_unbound_work_and_the_caller_returns_normally() -> None:
    turns = ActiveTurns()
    client = AgentFake()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def work() -> None:
        await turn.session.processing()
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async with turns.track(THREAD, ASKER, client) as turn:
        runner = asyncio.ensure_future(run_cancellable(turn, work()))
        await started.wait()
        assert turns.request_stop(THREAD, ASKER) is StopOutcome.STOPPED
        await asyncio.wait_for(runner, 1)  # returns, does not raise
    assert cancelled.is_set()
    assert [c["status"] for c in client.sessions] == ["processing", "active"]


async def test_a_shutdown_cancels_the_work_and_still_propagates() -> None:
    turns = ActiveTurns()
    client = AgentFake()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def work() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def handle() -> None:
        async with turns.track(THREAD, ASKER, client) as turn:
            await turn.session.processing()
            await run_cancellable(turn, work())

    task = asyncio.ensure_future(handle())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set() and turns.running(THREAD) == ()
    assert client.sessions[-1]["status"] == "active"  # settled on the way out, even then


async def test_the_works_own_failure_reaches_the_caller() -> None:
    turns = ActiveTurns()

    async def work() -> None:
        raise ValueError("handler bug")

    async with turns.track(THREAD, ASKER, AgentFake()) as turn:
        with pytest.raises(ValueError):
            await run_cancellable(turn, work())


def test_a_session_title_is_what_a_person_reads() -> None:
    assert session_title("<@UBOT> plan <https://x.example|the offsite> for <#C1|general> <!here>") == (
        "plan the offsite for general"
    )
    assert session_title("  \n ") is None
    long = session_title("word " * 40)
    assert long is not None and len(long) <= 80 and long.endswith("…")


async def test_a_renderer_hears_of_the_stop_however_late_it_asks() -> None:
    turns = ActiveTurns()
    heard: list[str] = []

    def broken() -> None:
        raise RuntimeError("renderer bug")

    async with turns.track(THREAD, ASKER, AgentFake()) as turn:
        turn.on_stop(broken)
        turn.on_stop(lambda: heard.append("early"))
        handle = Handle()
        turn.bind(handle)
        assert turns.request_stop(THREAD, ASKER) is StopOutcome.STOPPED
        turn.on_stop(lambda: heard.append("late"))
    assert heard == ["early", "late"] and handle.cancelled == 1


def test_a_title_keeps_a_links_address_and_drops_emoji_codes() -> None:
    assert session_title("see <https://docs.example.com/x> :rocket: now") == "see docs.example.com/x now"


def test_a_title_names_a_channel_slack_sent_without_its_name():
    from rb2.slack.sessions import session_title

    text = "What did I ask in <#C0CE6NB0LRL|> today?"
    assert session_title(text) == "What did I ask in today?"
    assert session_title(text, names={"C0CE6NB0LRL": "test-channel"}) == "What did I ask in test-channel today?"


async def test_mention_names_asks_slack_for_the_unnamed_ones_only():
    from types import SimpleNamespace

    from rb2.slack.sessions import mention_names

    asked = []

    async def conversations_info(*, channel):
        asked.append(channel)
        return {"channel": {"name": "test-channel"}}

    client = SimpleNamespace(web=SimpleNamespace(conversations_info=conversations_info))
    text = "<@UBOT1234567> in <#C0CE6NB0LRL|> and <#C1111111111|named>"
    assert await mention_names(client, text, skip="UBOT1234567") == {"C0CE6NB0LRL": "test-channel"}
    assert asked == ["C0CE6NB0LRL"]


@pytest.mark.parametrize(
    ("title", "shown"),
    [
        ("What did I ask in #test-channel today?", "What did I ask in test-channel today?"),
        ('Wyślij wiadomość: "test: ok"', 'Wyślij wiadomość – "test – ok"'),
        ("Standup at 10:30", "Standup at 10.30"),
    ],
)
def test_a_session_title_avoids_the_characters_slack_shows_as_underscores(title, shown):
    assert session_title_text(title) == shown
