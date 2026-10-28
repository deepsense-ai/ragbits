"""[ADR 0203] A native Stop relayed between processes that share one record store.

Two channel registries over one database stand in for two instances behind one PostgreSQL schema:
the one Slack delivered the Stop to runs nothing of the thread and relays it; the one running the
turn picks it up, holds the stopper to its stop policy and cancels the bound turn. On a store one
process owns, nothing is relayed.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from rb2.db import Database
from rb2.slack.events import SlackUser, ThreadKey
from rb2.slack.sessions import ActiveTurns, StopOutcome
from rb2.slack.stops import StopRelay
from rb2.slack.store import ThreadStore

from tests.test_slack_sessions import LegacyClient


class Handle:
    def __init__(self) -> None:
        self.cancelled = asyncio.Event()

    def cancel(self) -> None:
        self.cancelled.set()


@pytest.fixture
def shared(monkeypatch):
    """Make the session database read as shared across processes, as a PostgreSQL schema is."""
    monkeypatch.setattr(Database, "shared_across_processes", property(lambda self: True))


def _thread() -> tuple[ThreadKey, SlackUser, SlackUser]:
    tag = uuid.uuid4().hex[:8].upper()
    team = f"T{tag}"
    return ThreadKey(team, f"C{tag}", "1.0"), SlackUser(team, f"UASKER{tag}"), SlackUser(team, f"UOTHER{tag}")


async def _running(here: ActiveTurns, relay: StopRelay, thread: ThreadKey, requester: SlackUser):
    """A turn running in this process, registered and watching for relayed Stops, as the channel runs
    one; returns (handle, release, task, run token)."""
    handle, release, registered = Handle(), asyncio.Event(), asyncio.get_event_loop().create_future()

    async def turn() -> None:
        async with here.track(thread, requester, LegacyClient()) as active:
            active.bind(handle)
            run = await relay.register(thread, requester)
            registered.set_result(run)

            def deliver(by, streaming_ts):
                return here.request_stop(thread, by, streaming_ts=streaming_ts)

            watcher = asyncio.ensure_future(relay.watch(thread, run, deliver))
            try:
                await release.wait()
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                await relay.unregister(thread, run)

    task = asyncio.ensure_future(turn())
    run = await registered
    return handle, release, task, run


async def _end(release: asyncio.Event, task: asyncio.Task) -> None:
    release.set()
    await task


async def test_a_stop_delivered_to_another_process_cancels_the_run_where_it_runs(db_conn, shared):
    thread, asker, other = _thread()
    store = ThreadStore(db_conn)
    running, elsewhere = ActiveTurns(), ActiveTurns()
    relay = StopRelay(store, interval_s=0.01)
    handle, release, task, _run = await _running(running, relay, thread, asker)

    # Someone else's Stop, relayed: held to the policy where the turn runs — nothing stops, the
    # request is claimed, and a later allowed Stop is addressed afresh.
    assert elsewhere.request_stop(thread, other) is StopOutcome.NOTHING_RUNNING
    assert await relay.publish(thread, other) == 1
    await asyncio.sleep(0.1)
    assert not handle.cancelled.is_set()

    assert await relay.publish(thread, asker, streaming_ts=("9.000",)) == 1
    await asyncio.wait_for(handle.cancelled.wait(), 2)
    await _end(release, task)
    assert await store.runs_of(thread.team_id, thread.channel_id, thread.thread_ts) == []


async def test_a_stop_published_before_a_turn_registers_never_reaches_it(db_conn, shared):
    """The root's probe: a Stop for a thread nothing runs in is addressed to nobody, so the very next
    turn of that thread — however soon — is not cancelled by it."""
    thread, asker, _ = _thread()
    relay = StopRelay(ThreadStore(db_conn), interval_s=0.01)
    assert await relay.publish(thread, asker) == 0
    handle, release, task, _run = await _running(ActiveTurns(), relay, thread, asker)
    await asyncio.sleep(0.1)
    assert not handle.cancelled.is_set()
    await _end(release, task)


async def test_a_stop_left_for_a_run_that_ended_never_reaches_its_successor(db_conn, shared):
    """A Stop addressed to a run that ended before it claimed it goes with that run's cleanup; the
    next run of the thread — started at once — is untouched, and so is a delayed repeat of the Stop."""
    thread, asker, _ = _thread()
    store = ThreadStore(db_conn)
    slow = StopRelay(store, interval_s=60)  # never gets round to claiming
    handle, release, task, _first = await _running(ActiveTurns(), slow, thread, asker)
    assert await slow.publish(thread, asker) == 1
    await _end(release, task)  # ended before claiming: its request goes with it
    assert not handle.cancelled.is_set()

    relay = StopRelay(store, interval_s=0.01)
    successor, release, task, _second = await _running(ActiveTurns(), relay, thread, asker)
    await asyncio.sleep(0.1)
    assert not successor.cancelled.is_set()
    await _end(release, task)
    # The Stop pressed again later, with nothing running anywhere, reaches nobody.
    assert await relay.publish(thread, asker) == 0


async def test_a_late_cleanup_never_erases_a_successors_registration(db_conn, shared):
    thread, asker, _ = _thread()
    store = ThreadStore(db_conn)
    relay = StopRelay(store, interval_s=0.01)
    first = await relay.register(thread, asker)
    handle, release, task, second = await _running(ActiveTurns(), relay, thread, asker)
    await relay.unregister(thread, first)  # the first run's cleanup, landing after the second began
    assert await store.runs_of(thread.team_id, thread.channel_id, thread.thread_ts) == [second]
    assert await relay.publish(thread, asker) == 1
    await asyncio.wait_for(handle.cancelled.wait(), 2)
    await _end(release, task)


async def test_a_refused_stop_queued_after_an_allowed_one_does_not_hide_it(db_conn, shared):
    """The asker's Stop and then someone else's both land before the running process polls: each is
    its own request under the run, so the refused one is answered and the allowed one still stops."""
    thread, asker, other = _thread()
    store = ThreadStore(db_conn)
    slow = StopRelay(store, interval_s=60)
    here = ActiveTurns()
    handle, release = Handle(), asyncio.Event()
    async with here.track(thread, asker, LegacyClient()) as active:
        active.bind(handle)
        run = await slow.register(thread, asker)
        assert await slow.publish(thread, asker) == 1
        assert await slow.publish(thread, other) == 1
        assert await store.pending_stops(thread.team_id, thread.channel_id, thread.thread_ts, run) == 2
        outcomes = []

        def deliver(by, streaming_ts):
            outcomes.append(here.request_stop(thread, by, streaming_ts=streaming_ts))

        watcher = asyncio.ensure_future(StopRelay(store, interval_s=0.01).watch(thread, run, deliver))
        await asyncio.wait_for(handle.cancelled.wait(), 2)
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        await slow.unregister(thread, run)
    release.set()
    assert outcomes[0] is StopOutcome.STOPPED
    assert await store.pending_stops(thread.team_id, thread.channel_id, thread.thread_ts, run) == 0


@pytest.mark.skipif(
    __import__("os").environ.get("RAGBITS_TEST_BACKEND") == "postgres", reason="a PostgreSQL schema is shared"
)
async def test_on_a_store_one_process_owns_nothing_is_relayed(db_conn):
    thread, asker, _ = _thread()
    store = ThreadStore(db_conn)
    relay = StopRelay(store, interval_s=0.01)
    assert relay.enabled is False
    assert await relay.register(thread, asker) is None
    assert await relay.publish(thread, asker) == 0
    await asyncio.wait_for(relay.watch(thread, None, lambda by, ts: None), 1)  # returns at once
    assert await store.runs_of(thread.team_id, thread.channel_id, thread.thread_ts) == []


async def test_a_stop_received_by_another_instance_tears_the_sdk_run_down_where_it_runs(db_conn, shared, monkeypatch):
    """Two channel instances over one shared store: the Stop reaches the idle one, and the real turn
    on the other is cancelled through its bound turn handle — the SDK run torn down."""
    from ag_ui.core import RunStartedEvent
    from rb2.core.limits import FixedWindowLimit
    from rb2.core.principal import Principal
    from rb2.core.runtime import AgentRuntime
    from rb2.slack import InboundMessage, MessageHandler, SlackChannel
    from rb2.slack.account_link import slack_subject
    from rb2.slack.events import SessionStopped

    from tests.test_slack_handler import SCOPES, SETTINGS, FakeLinked, RecordingSlack, StubAdapter

    class Holding(StubAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.started, self.torn_down = asyncio.Event(), asyncio.Event()

        async def _gen(self, ctx):
            yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            self.started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.torn_down.set()
                raise

    tag = uuid.uuid4().hex[:8]
    adapter, linked = Holding(), FakeLinked()
    user = f"U-stop-{tag}"
    linked.links[("slack", slack_subject(SETTINGS.team_id, user))] = Principal(
        user_id=f"acct-{tag}", tenant_key=f"tenant-{tag}", roles=["slack"], groups=["slack"]
    )
    runtime = AgentRuntime(
        db=db_conn, adapters={"stub": adapter}, extensions={"scopes": SCOPES}, linked_identities=[linked]
    )

    def instance() -> SlackChannel:
        return SlackChannel(
            SETTINGS,
            client_factory=lambda tokens: RecordingSlack(),
            handler=MessageHandler(turn_cap=FixedWindowLimit(1000), append_interval_s=0.0),
        )

    running_here, idle_there = instance(), instance()
    msg = InboundMessage(
        team_id=SETTINGS.team_id,
        channel_id=f"D-{tag}",
        channel_type="im",
        user_id=user,
        ts="1.0",
        thread_ts="1.0",
        text="plan my week",
        is_mention=False,
    )
    import rb2.slack.stops as stops

    original = stops.StopRelay.__init__

    def quick(self, store, *, interval_s=0.02):  # the channel builds its relay with the default interval
        original(self, store, interval_s=interval_s)

    monkeypatch.setattr(stops.StopRelay, "__init__", quick)
    handling = asyncio.ensure_future(running_here._handle(runtime, msg))
    await asyncio.wait_for(adapter.started.wait(), 5)
    await idle_there._on_session_event(
        runtime, SessionStopped(thread=msg.thread_key, by=msg.sender, streaming_ts=(), event_id=f"Ev-{tag}")
    )
    await asyncio.wait_for(handling, 5)
    await asyncio.wait_for(idle_there.drain(), 5)
    assert adapter.torn_down.is_set() and len(running_here.turns) == 0


@pytest.mark.parametrize(
    ("action_id", "method", "value"),
    [
        ("ragbits_slack_confirm", "resume", "{token}"),
        ("ragbits_slack_decline", "answer", "{token}"),
        ("ragbits_slack_follow_up_0", "follow_up", "{token}:0"),
    ],
)
@pytest.mark.parametrize(("channel_type", "shared"), [("im", False), ("channel", True)])
async def test_a_click_is_tracked_in_the_thread_its_pending_row_names(
    db_conn, monkeypatch, action_id, method, value, channel_type, shared
):
    """The pending row the button stands for — written by the channel — names the thread a click runs
    in, whatever the payload's container says, and whether that thread is shared; a payload naming no
    thread at all (an ephemeral message) is tracked the same way."""
    from datetime import timedelta

    from rb2.core.runtime import AgentRuntime
    from rb2.slack import SlackChannel
    from rb2.slack import interactions as ui
    from rb2.slack.handler import MessageHandler
    from rb2.slack.sessions import current_turn
    from rb2.slack.store import Pending

    from tests.test_slack_handler import SETTINGS, RecordingSlack

    assert action_id in {ui.CONFIRM_TOOL, ui.DECLINE_ANSWER} or ui.is_follow_up(action_id)
    tag = uuid.uuid4().hex[:8]
    store = ThreadStore(db_conn)
    channel_id = f"D{tag}" if channel_type == "im" else f"C{tag}"
    pending = Pending(
        kind="confirm",
        team_id=SETTINGS.team_id,
        channel_id=channel_id,
        channel_type=channel_type,
        thread_ts="5.0",
        slack_user=f"U{tag}",
        tenant_id="t",
        user_id="acct",
        conversation_id="c",
        user_text="x",
    )
    token = await store.put_pending(pending, ttl=timedelta(minutes=5))
    seen = []

    async def record(self, *args, **kwargs) -> None:
        turn = current_turn()
        seen.append((turn.thread, turn.requester, turn.shared) if turn is not None else None)

    monkeypatch.setattr(MessageHandler, method, record)
    channel = SlackChannel(SETTINGS, client_factory=lambda tokens: RecordingSlack())
    runtime = AgentRuntime(db=db_conn, adapters={}, extensions={})
    for container in ({}, {"channel_id": "CELSEWHERE", "thread_ts": "9.9"}):
        payload = {
            "user": {"id": f"U{tag}"},
            "response_url": "https://hooks.slack.com/actions/x",
            "container": container,
        }
        await channel._act(runtime, payload, {"action_id": action_id, "value": value.format(token=token)})
    expected = (ThreadKey(SETTINGS.team_id, channel_id, "5.0"), SlackUser(SETTINGS.team_id, f"U{tag}"), shared)
    assert seen == [expected, expected]
    assert await store.peek_pending(token) is not None  # tracking only read it; the handler claims it


@pytest.mark.skipif(
    __import__("os").environ.get("RAGBITS_TEST_BACKEND") != "postgres", reason="needs a real shared PostgreSQL schema"
)
async def test_two_handles_on_one_postgres_schema_relay_a_stop_to_the_run_and_only_to_it(db_conn):
    """Two `Database` handles on one schema are two instances: the Stop one receives reaches the run
    the other registered — the asker's, after someone else's was refused — and a Stop published before
    the next run registers never reaches it."""
    import os

    second = Database.open_postgres(os.environ["RAGBITS_TEST_POSTGRES_DSN"], schema=db_conn.path.name)
    try:
        assert db_conn.shared_across_processes and second.shared_across_processes
        thread, asker, other = _thread()
        running = StopRelay(ThreadStore(db_conn), interval_s=0.02)
        elsewhere = StopRelay(ThreadStore(second), interval_s=0.02)

        handle, release, task, _run = await _running(ActiveTurns(), running, thread, asker)
        assert await elsewhere.publish(thread, other) == 1
        await asyncio.sleep(0.2)
        assert not handle.cancelled.is_set()
        assert await elsewhere.publish(thread, asker) == 1
        await asyncio.wait_for(handle.cancelled.wait(), 3)
        await _end(release, task)

        assert await elsewhere.publish(thread, asker) == 0  # nothing runs: addressed to nobody
        successor, release, task, _run = await _running(ActiveTurns(), running, thread, asker)
        await asyncio.sleep(0.2)
        assert not successor.cancelled.is_set()
        await _end(release, task)
    finally:
        second.close()
