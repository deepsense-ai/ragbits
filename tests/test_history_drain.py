"""The replication drain (@nb/adr/0035): ``AggregateClient`` over the aggregate routes and
``ReplicationDrain`` emptying the outbox with at-least-once delivery.

The aggregate is an ``httpx.MockTransport`` scripted per test; the outbox lives in a private
per-test database because ``core/replication_outbox`` is not tenant-scoped, so a shared session
file would let one test's queued rows ride another test's drain.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from rb2.history.drain import (
    BACKOFF_CEILING_S,
    AggregateClient,
    AggregateUnavailable,
    ReplicationDrain,
    build_drain,
)
from rb2.history.lease import NoLeases
from rb2.history.replication import DRAIN_BATCH_SIZE, depth, enqueue_envelope, pending
from rb2.history.tables import BLOBS, CORE_SCHEMA, REPLICATION_OUTBOX
from rb2.db import Database, apply_schemas

AGG_URL = "http://launcher.test/"
TABLES = [{"module": "core", "table": "turns", "key": [{"name": "tenant", "kind": "str"}]}]


# --------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------


class FakeAggregate:
    """A scripted ``/ragbits/aggregate`` behind ``httpx.MockTransport``: records every request and
    answers ``POST /turns`` from a queue of per-call result lists (or exceptions)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.turn_responses: list = []
        self.default_status = "applied"
        self.schema_status = 204
        self.blob_status = 204
        self.lease_response: tuple[int, dict] = (200, {"granted": True, "lease_generation": 3, "lease_until": "x"})
        self.release_status = 204

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/ragbits/aggregate/schema" and request.method == "PUT":
            return httpx.Response(self.schema_status, text="nope" if self.schema_status != 204 else "")
        if path.startswith("/ragbits/aggregate/blobs/") and request.method == "PUT":
            return httpx.Response(self.blob_status, text="" if self.blob_status == 204 else "bad blob")
        if path == "/ragbits/aggregate/leases" and request.method == "POST":
            status, body = self.lease_response
            return httpx.Response(status, json=body)
        if path == "/ragbits/aggregate/leases" and request.method == "DELETE":
            return httpx.Response(self.release_status, text="")
        if path == "/ragbits/aggregate/turns" and request.method == "POST":
            turns = json.loads(request.content)["turns"]
            if self.turn_responses:
                scripted = self.turn_responses.pop(0)
                if isinstance(scripted, Exception):
                    raise scripted
                if isinstance(scripted, httpx.Response):
                    return scripted
                return httpx.Response(200, json={"results": scripted})
            return httpx.Response(200, json={"results": [{"status": self.default_status} for _ in turns]})
        return httpx.Response(404, text="unknown route")

    def shipped(self) -> list[list[dict]]:
        """The envelopes of every ``POST /turns``, one list per call."""
        return [
            json.loads(r.content)["turns"]
            for r in self.requests
            if r.url.path == "/ragbits/aggregate/turns" and r.method == "POST"
        ]


def _client(aggregate: FakeAggregate, token: str = "tok") -> AggregateClient:
    client = AggregateClient(AGG_URL, token)
    client._http = httpx.AsyncClient(
        transport=httpx.MockTransport(aggregate.handler),
        base_url=client.url + "/ragbits/aggregate",
        headers={"Authorization": f"Bearer {token}"},
    )
    return client


@pytest.fixture
def aggregate() -> FakeAggregate:
    return FakeAggregate()


@pytest.fixture
async def client(aggregate):
    c = _client(aggregate)
    yield c
    await c.aclose()


@pytest.fixture
def outbox_db(tmp_path) -> Database:
    """A private database per test: the outbox is global, so isolation needs its own file."""
    db = Database.open(tmp_path / "drain.redb")
    apply_schemas(db, {"core": CORE_SCHEMA})
    return db


def _enqueue(db: Database, tenant: str, n: int = 1, *, conversation_id: str | None = "conv", **extra) -> list[int]:
    ids = []
    with db.write_sync(replicate=False) as txn:
        for _ in range(n):
            ids.append(
                enqueue_envelope(
                    txn,
                    turn_id=uuid.uuid4().hex,
                    tenant=tenant,
                    conversation_id=conversation_id,
                    rows=[{"table": "core/turns", "key": [tenant, "t1"], "value": {"x": 1}}],
                    blob_refs=extra.get("blob_refs", []),
                    kind=extra.get("kind", "turn"),
                )
            )
    return ids


def _queued(db: Database) -> list[int]:
    with db.read() as view:
        return [oid for oid, _ in pending(view, 1000)]


def _store_blob(db: Database, tenant: str, ref: str, data: bytes | None, media_type: str | None = "image/png") -> None:
    with db.write_sync(replicate=False) as txn:
        txn.put(
            BLOBS, (tenant, ref), {"data": data, "media_type": media_type, "created_at": datetime.now(timezone.utc)}
        )


def _drain(db, client, *, interval_s: float = 5.0, leases=None, instance_id: str = "inst-1") -> ReplicationDrain:
    return ReplicationDrain(db, client, tables=TABLES, instance_id=instance_id, interval_s=interval_s, leases=leases)


# --------------------------------------------------------------------------------------
# AggregateClient
# --------------------------------------------------------------------------------------


def test_client_strips_trailing_slash_and_sets_bearer():
    client = AggregateClient("http://launcher.test///", "secret", timeout_s=1.0)
    assert client.url == "http://launcher.test"
    assert str(client._http.base_url).rstrip("/") == "http://launcher.test/ragbits/aggregate"
    assert client._http.headers["Authorization"] == "Bearer secret"


async def test_register_schema_puts_tables(aggregate, client):
    await client.register_schema(TABLES)
    (req,) = aggregate.requests
    assert req.method == "PUT"
    assert req.headers["Authorization"] == "Bearer tok"
    assert json.loads(req.content) == {"tables": TABLES}


async def test_register_schema_409_is_raised_as_is(aggregate, client):
    aggregate.schema_status = 409
    with pytest.raises(RuntimeError, match="refused the schema: 409"):
        await client.register_schema(TABLES)


async def test_send_wraps_transport_errors_as_unavailable(aggregate, client):
    aggregate.turn_responses.append(httpx.ConnectError("boom"))
    with pytest.raises(AggregateUnavailable, match="launcher.test: boom"):
        await client.ship([{"turn_id": "a"}])


async def test_send_treats_5xx_as_unavailable(aggregate, client):
    aggregate.turn_responses.append(httpx.Response(503, text="overloaded"))
    with pytest.raises(AggregateUnavailable, match="503 overloaded"):
        await client.ship([{"turn_id": "a"}])


async def test_put_blob_sends_bytes_with_media_type(aggregate, client):
    await client.put_blob("t1", "sha256-abc", "image/png", b"\x89PNG")
    (req,) = aggregate.requests
    assert req.url.path == "/ragbits/aggregate/blobs/t1/sha256-abc"
    assert req.headers["Content-Type"] == "image/png"
    assert req.content == b"\x89PNG"


async def test_put_blob_defaults_media_type_and_refuses_non_204(aggregate, client):
    await client.put_blob("t1", "d", "", b"x")
    assert aggregate.requests[-1].headers["Content-Type"] == "application/octet-stream"
    aggregate.blob_status = 400
    with pytest.raises(RuntimeError, match="refused blob d: 400"):
        await client.put_blob("t1", "d", "", b"x")


async def test_acquire_lease_returns_granted_and_refused_bodies(aggregate, client):
    granted = await client.acquire_lease("t1", "c1", "inst", ttl_s=30)
    assert granted == {"granted": True, "lease_generation": 3, "lease_until": "x"}
    assert json.loads(aggregate.requests[-1].content) == {
        "tenant": "t1",
        "conversation_id": "c1",
        "instance_id": "inst",
        "ttl_s": 30,
    }
    aggregate.lease_response = (409, {"granted": False, "owner_instance": "other", "lease_until": "y"})
    refused = await client.acquire_lease("t1", "c1", "inst", ttl_s=30)
    assert refused["granted"] is False and refused["owner_instance"] == "other"


async def test_acquire_lease_other_status_is_unavailable(aggregate, client):
    aggregate.lease_response = (418, {})
    with pytest.raises(AggregateUnavailable, match="POST /leases → 418"):
        await client.acquire_lease("t1", "c1", "inst", ttl_s=30)


async def test_release_lease_deletes_and_refuses_non_204(aggregate, client):
    await client.release_lease("t1", "c1", "inst")
    req = aggregate.requests[-1]
    assert req.method == "DELETE"
    assert json.loads(req.content) == {"tenant": "t1", "conversation_id": "c1", "instance_id": "inst"}
    aggregate.release_status = 400
    with pytest.raises(AggregateUnavailable, match="DELETE /leases → 400"):
        await client.release_lease("t1", "c1", "inst")


async def test_ship_posts_envelopes_with_wire_encoding(aggregate, client):
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    aggregate.turn_responses.append([{"status": "applied"}])
    results = await client.ship([{"turn_id": "a", "rows": [{"value": {"at": when, "raw": b"\x00\x01"}}]}])
    assert results == [{"status": "applied"}]
    req = aggregate.requests[-1]
    assert req.headers["Content-Type"] == "application/json"
    body = json.loads(req.content)
    assert body["turns"][0]["rows"][0]["value"] == {"at": when.isoformat(), "raw": {"$bytes": "AAE="}}


async def test_ship_refuses_non_200_and_result_count_mismatch(aggregate, client):
    aggregate.turn_responses.append(httpx.Response(400, text="bad"))
    with pytest.raises(AggregateUnavailable, match="POST /turns → 400 bad"):
        await client.ship([{"turn_id": "a"}])
    aggregate.turn_responses.append([{"status": "applied"}])
    with pytest.raises(AggregateUnavailable, match="1 results for 2 turns"):
        await client.ship([{"turn_id": "a"}, {"turn_id": "b"}])
    aggregate.turn_responses.append(httpx.Response(200, json={}))
    with pytest.raises(AggregateUnavailable, match="0 results for 1 turns"):
        await client.ship([{"turn_id": "a"}])


# --------------------------------------------------------------------------------------
# ReplicationDrain — construction and one drain
# --------------------------------------------------------------------------------------


def test_drain_defaults_to_no_leases(outbox_db, aggregate):
    drain = _drain(outbox_db, _client(aggregate))
    assert isinstance(drain.leases, NoLeases)
    assert drain.instance_id == "inst-1" and drain.interval_s == 5.0 and drain.tables == TABLES
    assert drain._task is None and drain._schema_registered is False


def test_build_drain_wires_client_tables_and_leases(outbox_db):
    from rb2.history.lease import ConversationLeases

    drain = build_drain(
        outbox_db,
        {"core": CORE_SCHEMA},
        target=("http://l.test/", "tok"),
        instance_id="i",
        interval_s=2.0,
        lease_ttl_s=9,
    )
    assert drain.client.url == "http://l.test"
    assert isinstance(drain.leases, ConversationLeases)
    assert drain.leases.ttl_s == 9 and drain.leases.client is drain.client
    assert any(t["table"] == "replication_outbox" for t in drain.tables) is False  # outbox itself never replicates
    assert any(t["table"] == "turns" or t["module"] == "core" for t in drain.tables)


async def test_drain_registers_schema_once_then_ships_and_acknowledges(outbox_db, aggregate, client, tenant):
    ids = _enqueue(outbox_db, tenant, 3)
    drain = _drain(outbox_db, client)
    assert await drain.drain() == 3
    assert _queued(outbox_db) == []
    (batch,) = aggregate.shipped()
    assert [e["seq"] for e in batch] == ids
    assert batch[0]["instance_id"] == "inst-1" and batch[0]["lease_generation"] == 0
    assert batch[0]["tenant"] == tenant and batch[0]["conversation_id"] == "conv"
    assert batch[0]["rows"][0]["key"] == [tenant, "t1"]
    # A second drain of an empty outbox neither re-registers the schema nor ships.
    assert await drain.drain() == 0
    assert [r.url.path for r in aggregate.requests].count("/ragbits/aggregate/schema") == 1
    assert len(aggregate.shipped()) == 1


async def test_failed_ship_leaves_outbox_intact(outbox_db, aggregate, client, tenant):
    ids = _enqueue(outbox_db, tenant, 2)
    aggregate.turn_responses.append(httpx.Response(502, text="bad gateway"))
    drain = _drain(outbox_db, client)
    with pytest.raises(AggregateUnavailable):
        await drain.drain()
    assert _queued(outbox_db) == ids
    # The schema registration survives the failure; the retry goes straight to /turns.
    assert await drain.drain() == 2
    assert _queued(outbox_db) == []


async def test_schema_refusal_propagates_and_ships_nothing(outbox_db, aggregate, client, tenant):
    ids = _enqueue(outbox_db, tenant, 1)
    aggregate.schema_status = 409
    drain = _drain(outbox_db, client)
    with pytest.raises(RuntimeError, match="refused the schema"):
        await drain.drain()
    assert drain._schema_registered is False
    assert aggregate.shipped() == [] and _queued(outbox_db) == ids


async def test_partial_ship_acknowledges_only_confirmed_envelopes(outbox_db, aggregate, client, tenant, caplog):
    a, b, c, d, e = _enqueue(outbox_db, tenant, 5)
    aggregate.turn_responses.append(
        [
            {"status": "applied"},
            {"status": "duplicate"},
            {"status": "error", "message": "launcher hiccup"},
            {"status": "blobs_missing", "missing": ["blob://x"]},
            {"status": "applied"},
        ]
    )
    drain = _drain(outbox_db, client)
    with (
        caplog.at_level(logging.WARNING, logger="rb2.history.drain"),
        pytest.raises(AggregateUnavailable, match="2 turn\\(s\\) of the batch were not acknowledged"),
    ):
        await drain.drain()
    assert _queued(outbox_db) == [c, d]
    assert "launcher hiccup" in caplog.text and "blob://x" in caplog.text


async def test_stale_lease_and_invalid_are_final(outbox_db, aggregate, client, tenant, caplog):
    _enqueue(outbox_db, tenant, 2)
    aggregate.turn_responses.append(
        [
            {"status": "stale_lease", "owner_instance": "other", "lease_generation": 7},
            {"status": "invalid", "message": "no such table"},
        ]
    )
    drain = _drain(outbox_db, client)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        assert await drain.drain() == 2
    assert _queued(outbox_db) == []
    assert "lease held by other at generation 7" in caplog.text
    assert "dropped as invalid: no such table" in caplog.text


async def test_drain_loops_over_full_batches(outbox_db, aggregate, client, tenant):
    _enqueue(outbox_db, tenant, DRAIN_BATCH_SIZE + 2)
    drain = _drain(outbox_db, client)
    assert await drain.drain() == DRAIN_BATCH_SIZE + 2
    sizes = [len(b) for b in aggregate.shipped()]
    assert sizes == [DRAIN_BATCH_SIZE, 2]
    assert _queued(outbox_db) == []


class _HeldLeases:
    """A lease keeper that refuses one conversation: ``None`` stalls the batch."""

    def __init__(self, held: str) -> None:
        self.held = held
        self.released = False

    async def generation_for(self, tenant: str, conversation_id: str | None) -> int | None:
        return None if conversation_id == self.held else 5

    async def release_all(self) -> None:
        self.released = True


async def test_contested_lease_stalls_the_queue_behind_it(outbox_db, aggregate, client, tenant):
    (a,) = _enqueue(outbox_db, tenant, 1, conversation_id="mine")
    (b,) = _enqueue(outbox_db, tenant, 1, conversation_id="theirs")
    (c,) = _enqueue(outbox_db, tenant, 1, conversation_id="mine")
    drain = _drain(outbox_db, client, leases=_HeldLeases("theirs"))
    assert await drain.drain() == 1
    (batch,) = aggregate.shipped()
    assert [e["seq"] for e in batch] == [a] and batch[0]["lease_generation"] == 5
    assert _queued(outbox_db) == [b, c]


async def test_stalled_head_ships_nothing(outbox_db, aggregate, client, tenant):
    ids = _enqueue(outbox_db, tenant, 2, conversation_id="theirs")
    drain = _drain(outbox_db, client, leases=_HeldLeases("theirs"))
    assert await drain.drain() == 0
    assert aggregate.shipped() == [] and _queued(outbox_db) == ids


async def test_aclose_releases_leases_and_closes_client(outbox_db, aggregate):
    leases = _HeldLeases("x")
    client = _client(aggregate)
    drain = _drain(outbox_db, client, leases=leases)
    await drain.aclose()
    assert leases.released is True
    assert client._http.is_closed


# --------------------------------------------------------------------------------------
# Blobs go ahead of the envelope
# --------------------------------------------------------------------------------------


async def test_blobs_are_uploaded_before_the_envelope_ships(outbox_db, aggregate, client, tenant):
    _store_blob(outbox_db, tenant, "blob://abc", b"bytes-abc")
    _store_blob(outbox_db, tenant, "rawdigest", b"bytes-raw", media_type=None)
    _enqueue(outbox_db, tenant, 1, blob_refs=["blob://abc", "rawdigest"])
    drain = _drain(outbox_db, client)
    assert await drain.drain() == 1
    paths = [r.url.path for r in aggregate.requests]
    assert paths == [
        "/ragbits/aggregate/schema",
        f"/ragbits/aggregate/blobs/{tenant}/abc",
        f"/ragbits/aggregate/blobs/{tenant}/rawdigest",
        "/ragbits/aggregate/turns",
    ]
    put_abc, put_raw = aggregate.requests[1], aggregate.requests[2]
    assert put_abc.content == b"bytes-abc" and put_abc.headers["Content-Type"] == "image/png"
    assert put_raw.content == b"bytes-raw" and put_raw.headers["Content-Type"] == "application/octet-stream"
    (batch,) = aggregate.shipped()
    assert batch[0]["blob_refs"] == ["blob://abc", "rawdigest"]


async def test_erased_blob_is_dropped_from_the_envelope(outbox_db, aggregate, client, tenant, caplog):
    _store_blob(outbox_db, tenant, "blob://kept", b"k")
    _store_blob(outbox_db, tenant, "blob://dataless", None)
    _enqueue(outbox_db, tenant, 1, blob_refs=["blob://kept", "blob://gone", "blob://dataless"])
    drain = _drain(outbox_db, client)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        assert await drain.drain() == 1
    (batch,) = aggregate.shipped()
    assert batch[0]["blob_refs"] == ["blob://kept"]
    assert "blob blob://gone of tenant" in caplog.text
    assert "blob blob://dataless of tenant" in caplog.text
    assert sum(1 for r in aggregate.requests if "/blobs/" in r.url.path) == 1


async def test_blob_refusal_keeps_the_turn_queued(outbox_db, aggregate, client, tenant):
    _store_blob(outbox_db, tenant, "blob://abc", b"x")
    ids = _enqueue(outbox_db, tenant, 1, blob_refs=["blob://abc"])
    aggregate.blob_status = 500
    drain = _drain(outbox_db, client)
    with pytest.raises(AggregateUnavailable, match="500"):
        await drain.drain()
    assert _queued(outbox_db) == ids and aggregate.shipped() == []


# --------------------------------------------------------------------------------------
# drain_until — the shutdown drain
# --------------------------------------------------------------------------------------


async def test_drain_until_zero_deadline_is_a_no_op(outbox_db, aggregate, client, tenant):
    ids = _enqueue(outbox_db, tenant, 1)
    drain = _drain(outbox_db, client)
    await drain.drain_until(0)
    assert aggregate.requests == [] and _queued(outbox_db) == ids


async def test_drain_until_ships_everything_quietly(outbox_db, aggregate, client, tenant, caplog):
    _enqueue(outbox_db, tenant, 2)
    drain = _drain(outbox_db, client)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        await drain.drain_until(5.0)
    assert _queued(outbox_db) == [] and caplog.text == ""


async def test_drain_until_reports_failure_and_what_is_left(outbox_db, aggregate, client, tenant, caplog):
    _enqueue(outbox_db, tenant, 2)
    aggregate.turn_responses.append(httpx.ConnectError("down"))
    drain = _drain(outbox_db, client)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        await drain.drain_until(5.0)
    assert "shutdown drain failed" in caplog.text
    assert "exiting with 2 turn(s) still queued" in caplog.text


async def test_drain_until_times_out(outbox_db, aggregate, client, tenant, caplog, monkeypatch):
    _enqueue(outbox_db, tenant, 1)
    drain = _drain(outbox_db, client)

    async def slow_drain():
        await asyncio.sleep(10)
        return 0

    monkeypatch.setattr(drain, "drain", slow_drain)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        await drain.drain_until(0.01)
    assert "shutdown drain did not finish within 0s" in caplog.text
    assert "1 turn(s) still queued" in caplog.text


# --------------------------------------------------------------------------------------
# The loop: start / run / nudge / stop / backoff
# --------------------------------------------------------------------------------------


class _Turns:
    """Counts the sweep loop's turns via ``_report_depth``; patched ``wait_for`` lets us see
    the backoff each turn waits with and stop the loop after a bounded number of turns."""

    def __init__(self, drain: ReplicationDrain, monkeypatch, *, stop_after: int) -> None:
        self.timeouts: list[float] = []
        self.done = asyncio.Event()
        self.stop_after = stop_after
        self._real_wait_for = asyncio.wait_for

        async def wait_for(awaitable, timeout):
            self.timeouts.append(timeout)
            if len(self.timeouts) > stop_after:
                awaitable.close()
                self.done.set()
                await asyncio.Event().wait()  # park here until stop() cancels us
            # Instead of waiting the interval: a set wake flag is seen at once, a clear one
            # reads as the sweep timer firing.
            if drain._wake.is_set():
                return await self._real_wait_for(awaitable, timeout)
            awaitable.close()
            raise asyncio.TimeoutError

        monkeypatch.setattr(asyncio, "wait_for", wait_for)

    async def wait(self) -> None:
        await self._real_wait_for(self.done.wait(), 5)


async def test_start_ships_what_the_last_run_left_then_stops_cleanly(outbox_db, aggregate, client, tenant, monkeypatch):
    _enqueue(outbox_db, tenant, 2)
    drain = _drain(outbox_db, client, interval_s=5.0)
    turns = _Turns(drain, monkeypatch, stop_after=1)
    task = drain.start()
    assert task.get_name() == "replication-drain" and drain._task is task
    await turns.wait()
    assert _queued(outbox_db) == []
    assert turns.timeouts == [5.0, 5.0]  # a clean turn waits the plain interval
    await drain.stop()
    assert task.cancelled() and drain._task is None
    await drain.stop()  # idempotent


async def test_nudge_wakes_the_drain_before_the_interval(outbox_db, aggregate, client, tenant):
    drain = _drain(outbox_db, client, interval_s=3600.0)
    drain.nudge()  # before start: no loop yet, nothing to do
    task = drain.start()
    await asyncio.sleep(0.05)  # the start-up sweep empties (nothing queued) and the loop parks
    assert aggregate.shipped() == []
    _enqueue(outbox_db, tenant, 1)
    drain.nudge("ignored", "positional", "args")
    for _ in range(100):
        await asyncio.sleep(0.01)
        if _queued(outbox_db) == []:
            break
    assert _queued(outbox_db) == []
    assert len(aggregate.shipped()) == 1
    await drain.stop()
    assert task.cancelled()
    drain.nudge()  # after stop the loop still exists; the nudge just sets a flag no one reads


async def test_nudge_is_safe_from_another_thread(outbox_db, aggregate, client, tenant):
    drain = _drain(outbox_db, client, interval_s=3600.0)
    drain.start()
    await asyncio.sleep(0.02)
    _enqueue(outbox_db, tenant, 1)
    await asyncio.to_thread(drain.nudge)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if _queued(outbox_db) == []:
            break
    assert _queued(outbox_db) == []
    await drain.stop()


async def test_nudge_after_loop_closed_is_a_no_op(outbox_db, aggregate):
    drain = _drain(outbox_db, _client(aggregate))
    loop = asyncio.new_event_loop()
    loop.close()
    drain._loop = loop
    drain.nudge()  # must not raise on a closed loop


async def test_run_backs_off_while_unavailable_and_logs_once(outbox_db, aggregate, client, tenant, monkeypatch, caplog):
    _enqueue(outbox_db, tenant, 1)
    aggregate.turn_responses.extend([httpx.ConnectError("down")] * 3)
    drain = _drain(outbox_db, client, interval_s=5.0)
    turns = _Turns(drain, monkeypatch, stop_after=4)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        drain.start()
        await turns.wait()
        await drain.stop()
    # 3 failures double the interval 5→10→20→40; the 4th turn succeeds and resets it.
    assert turns.timeouts == [5.0, 10.0, 20.0, 40.0, 5.0]
    assert caplog.text.count("aggregate unavailable, retrying") == 1
    assert "retrying in 10s" in caplog.text
    assert _queued(outbox_db) == []
    assert drain._unavailable_logged is False


async def test_run_backoff_is_capped_and_other_errors_are_logged(
    outbox_db, aggregate, client, tenant, monkeypatch, caplog
):
    _enqueue(outbox_db, tenant, 1)
    aggregate.schema_status = 500  # register_schema -> AggregateUnavailable, forever
    drain = _drain(outbox_db, client, interval_s=20.0)
    turns = _Turns(drain, monkeypatch, stop_after=3)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        drain.start()
        await turns.wait()
        await drain.stop()
    assert turns.timeouts == [20.0, 40.0, BACKOFF_CEILING_S, BACKOFF_CEILING_S]


async def test_run_logs_unexpected_exceptions_and_keeps_going(
    outbox_db, aggregate, client, tenant, monkeypatch, caplog
):
    _enqueue(outbox_db, tenant, 1)
    aggregate.schema_status = 409  # a RuntimeError, not AggregateUnavailable
    drain = _drain(outbox_db, client, interval_s=5.0)
    turns = _Turns(drain, monkeypatch, stop_after=2)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        drain.start()
        await turns.wait()
        await drain.stop()
    assert turns.timeouts == [5.0, 10.0, 20.0]
    assert caplog.text.count("replication drain failed; retrying") == 2


# --------------------------------------------------------------------------------------
# Operator visibility
# --------------------------------------------------------------------------------------


async def test_report_depth_warns_once_about_a_stale_head(outbox_db, aggregate, client, tenant, caplog):
    (oid,) = _enqueue(outbox_db, tenant, 1)
    drain = _drain(outbox_db, client)
    with caplog.at_level(logging.WARNING, logger="rb2.history.drain"):
        await drain._report_depth()  # fresh: quiet
        assert caplog.text == ""
        with outbox_db.write_sync(replicate=False) as txn:
            row = txn.get(REPLICATION_OUTBOX, (oid,))
            row["created_at"] = datetime.now(timezone.utc) - timedelta(minutes=5)
            txn.put(REPLICATION_OUTBOX, (oid,), row)
        await drain._report_depth()
        await drain._report_depth()
    assert caplog.text.count("replication outbox: 1 turn(s) queued") == 1
    assert drain._stale_warned is True
    # Once the queue empties the warning re-arms.
    await drain.drain()
    await drain._report_depth()
    assert drain._stale_warned is False
    with outbox_db.read() as view:
        assert depth(view) == (0, None)
