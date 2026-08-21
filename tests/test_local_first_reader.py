"""The HTTP reader half of ``rb2.history.local_first`` (@nb/adr/0032): ``AggregateReader``
against a mocked ``/ragbits/aggregate/*`` launcher, the ``tolerant`` swallow-and-fall-back
contract, and the ``install``/``reader_for``/``supplemented_*`` seam the stores read through.

Runs against the shared embedded ``db`` database; rows are tenant-prefixed so the ``tenant``
fixture isolates each test. The aggregate is an ``httpx.MockTransport`` — no network.
"""

from __future__ import annotations

import json
import logging
import types
import uuid

import httpx
import pytest
from rb2.history import local_first
from rb2.history.drain import ROUTE_PREFIX, AggregateUnavailable
from rb2.history.local_first import (
    PAGE_SIZE,
    AggregateReader,
    install,
    reader_for,
    supplemented_get,
    supplemented_prefix,
)
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS

BASE = "http://aggregate.test"
TOKEN = "project-token"


def _reader(handler, **kw) -> AggregateReader:
    """A real ``AggregateReader`` whose client is rewired onto ``handler`` (same base URL and
    bearer header, so the handler sees exactly what the launcher would)."""
    reader = AggregateReader(BASE + "/", TOKEN, **kw)
    reader._http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url=reader._http.base_url,
        headers=reader._http.headers,
    )
    return reader


def _rows_response(rows: list[dict], next_key=None) -> httpx.Response:
    return httpx.Response(200, json={"rows": rows, "next": next_key})


@pytest.fixture
async def closing():
    readers: list[AggregateReader] = []
    yield readers.append
    for reader in readers:
        await reader.aclose()


# --------------------------------------------------------------------------------------
# AggregateReader: read_range / get / get_blob / _send
# --------------------------------------------------------------------------------------


async def test_init_strips_trailing_slash_and_sets_bearer(closing):
    reader = AggregateReader(BASE + "/", TOKEN, timeout_s=3.0)
    closing(reader)
    assert reader.url == BASE
    assert str(reader._http.base_url).rstrip("/") == BASE + ROUTE_PREFIX
    assert reader._http.headers["authorization"] == f"Bearer {TOKEN}"


async def test_read_range_follows_pages_to_the_end_and_decodes(closing, tenant):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        params = request.url.params
        if "after" not in params:
            return _rows_response(
                [{"key": [tenant, "c1", 1], "value": {"seq": 1, "created_at": "2024-01-01T00:00:00+00:00"}}],
                next_key=[tenant, "c1", 1],
            )
        assert json.loads(params["after"]) == [tenant, "c1", 1]
        return _rows_response([{"key": [tenant, "c1", 2], "value": {"seq": 2}}])

    reader = _reader(handler)
    closing(reader)
    rows = await reader.read_range(AGUI_EVENTS, tenant, "c1")

    assert [key for key, _ in rows] == [(tenant, "c1", 1), (tenant, "c1", 2)]
    assert rows[0][1]["created_at"].year == 2024
    assert len(seen) == 2
    first = seen[0]
    assert first.url.path == ROUTE_PREFIX + "/rows"
    assert first.headers["authorization"] == f"Bearer {TOKEN}"
    assert first.url.params["module"] == AGUI_EVENTS.module_id
    assert first.url.params["table"] == AGUI_EVENTS.name
    assert json.loads(first.url.params["key_prefix"]) == [tenant, "c1"]
    assert first.url.params["limit"] == str(PAGE_SIZE)


async def test_read_range_400_reads_as_no_rows(closing, tenant, caplog):
    reader = _reader(lambda request: httpx.Response(400, text="unknown table"))
    closing(reader)
    with caplog.at_level(logging.DEBUG, logger="rb2.history.local_first"):
        assert await reader.read_range(CONVERSATIONS, tenant) == []
    assert "aggregate refused" in caplog.text


async def test_read_range_missing_rows_key_is_empty(closing, tenant):
    reader = _reader(lambda request: httpx.Response(200, json={}))
    closing(reader)
    assert await reader.read_range(CONVERSATIONS, tenant) == []


@pytest.mark.parametrize("status", [401, 404])
async def test_read_range_unexpected_status_is_unavailable(closing, tenant, status):
    reader = _reader(lambda request: httpx.Response(status, text="nope"))
    closing(reader)
    with pytest.raises(AggregateUnavailable, match=f"GET /rows → {status}"):
        await reader.read_range(CONVERSATIONS, tenant)


async def test_send_maps_5xx_and_transport_errors_to_unavailable(closing, tenant):
    reader = _reader(lambda request: httpx.Response(503, text="down"))
    closing(reader)
    with pytest.raises(AggregateUnavailable, match="503"):
        await reader.read_range(CONVERSATIONS, tenant)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    reader = _reader(boom)
    closing(reader)
    with pytest.raises(AggregateUnavailable, match="refused") as info:
        await reader.read_range(CONVERSATIONS, tenant)
    assert isinstance(info.value.__cause__, httpx.ConnectError)


async def test_get_returns_first_row_value_or_none(closing, tenant):
    def handler(request: httpx.Request) -> httpx.Response:
        prefix = json.loads(request.url.params["key_prefix"])
        if prefix == [tenant, "hit"]:
            return _rows_response([{"key": [tenant, "hit"], "value": {"title": "remote"}}])
        return _rows_response([])

    reader = _reader(handler)
    closing(reader)
    assert await reader.get(CONVERSATIONS, (tenant, "hit")) == {"title": "remote"}
    assert await reader.get(CONVERSATIONS, (tenant, "miss")) is None


async def test_get_blob(closing, tenant):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        if request.url.path == f"{ROUTE_PREFIX}/blobs/{tenant}/png":
            return httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})
        if request.url.path == f"{ROUTE_PREFIX}/blobs/{tenant}/untyped":
            return httpx.Response(200, content=b"raw")
        if request.url.path == f"{ROUTE_PREFIX}/blobs/{tenant}/forbidden":
            return httpx.Response(403, text="no")
        return httpx.Response(404)

    reader = _reader(handler)
    closing(reader)
    assert await reader.get_blob(tenant, "png") == (b"\x89PNG", "image/png")
    assert await reader.get_blob(tenant, "untyped") == (b"raw", "application/octet-stream")
    assert await reader.get_blob(tenant, "missing") is None
    with pytest.raises(AggregateUnavailable, match="GET /blobs → 403"):
        await reader.get_blob(tenant, "forbidden")


# --------------------------------------------------------------------------------------
# tolerant — the heart of local-first
# --------------------------------------------------------------------------------------


async def test_tolerant_passes_through_a_successful_read(closing, tenant):
    reader = _reader(lambda request: _rows_response([{"key": [tenant, "c"], "value": {"x": 1}}]))
    closing(reader)
    assert await reader.tolerant(reader.read_range(CONVERSATIONS, tenant), []) == [((tenant, "c"), {"x": 1})]


async def test_tolerant_falls_back_when_aggregate_is_down_and_rate_limits_warning(closing, tenant, caplog, monkeypatch):
    reader = _reader(lambda request: httpx.Response(500, text="boom"))
    closing(reader)
    # Only the reader's clock is faked: ``local_first.time`` is rebound to a stub whose
    # ``monotonic`` replays a scripted sequence, leaving asyncio's real clock alone.
    clock = iter([100.0, 130.0, 200.0])
    monkeypatch.setattr(local_first, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))

    with caplog.at_level(logging.WARNING, logger="rb2.history.local_first"):
        assert await reader.tolerant(reader.read_range(CONVERSATIONS, tenant), []) == []
        assert await reader.tolerant(reader.get(CONVERSATIONS, (tenant, "c")), None) is None
        assert await reader.tolerant(reader.get_blob(tenant, "d"), "fallback") == "fallback"

    warnings = [r for r in caplog.records if "local-only" in r.getMessage()]
    # t=100 warns, t=130 is inside WARN_EVERY_S, t=200 warns again.
    assert len(warnings) == 2


async def test_tolerant_does_not_swallow_other_errors(closing):
    reader = _reader(lambda request: httpx.Response(200))
    closing(reader)

    async def broken():
        raise ValueError("not an aggregate problem")

    with pytest.raises(ValueError):
        await reader.tolerant(broken(), None)


# --------------------------------------------------------------------------------------
# install / reader_for / supplemented_prefix / supplemented_get
# --------------------------------------------------------------------------------------


async def test_install_and_uninstall(db, closing):
    reader = _reader(lambda request: _rows_response([]))
    closing(reader)
    other = _reader(lambda request: _rows_response([]))
    closing(other)
    assert reader_for(db) is None

    uninstall = install(db, reader)
    try:
        assert reader_for(db) is reader
        # A later install replaces the reader; the stale uninstall leaves the new one alone.
        install(db, other)
        assert reader_for(db) is other
        uninstall()
        assert reader_for(db) is other
    finally:
        local_first._READERS.pop(id(db), None)
    assert reader_for(db) is None


@pytest.fixture
async def installed(db, closing):
    """A reader for ``db`` serving whatever ``remote`` holds, uninstalled at teardown."""
    remote: dict[str, list[dict]] = {"rows": []}
    state = {"calls": 0, "down": False}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["down"]:
            return httpx.Response(502, text="gateway")
        prefix = json.loads(request.url.params["key_prefix"])
        matching = [r for r in remote["rows"] if r["key"][: len(prefix)] == prefix]
        return _rows_response(matching)

    reader = _reader(handler)
    closing(reader)
    uninstall = install(db, reader)
    yield remote, state
    uninstall()


def _put_local(db, tenant, conversation_id, value):
    with db.write_sync() as txn:
        txn.put(CONVERSATIONS, (tenant, conversation_id), value)


async def test_supplemented_prefix_without_reader_is_local_only(db, tenant):
    assert reader_for(db) is None
    _put_local(db, tenant, "a", {"title": "local"})
    assert await supplemented_prefix(db, CONVERSATIONS, tenant) == [((tenant, "a"), {"title": "local"})]


async def test_supplemented_prefix_merges_local_over_remote(db, tenant, installed):
    remote, _state = installed
    _put_local(db, tenant, "b", {"title": "local-b"})
    _put_local(db, tenant, "c", {"title": "local-c"})
    remote["rows"] = [
        {"key": [tenant, "c"], "value": {"title": "remote-c"}},
        {"key": [tenant, "a"], "value": {"title": "remote-a"}},
        {"key": ["other-" + uuid.uuid4().hex[:6], "z"], "value": {}},
    ]
    rows = await supplemented_prefix(db, CONVERSATIONS, tenant)
    assert rows == [
        ((tenant, "a"), {"title": "remote-a"}),
        ((tenant, "b"), {"title": "local-b"}),
        ((tenant, "c"), {"title": "local-c"}),
    ]


async def test_supplemented_prefix_degrades_to_local_when_aggregate_is_down(db, tenant, installed):
    remote, state = installed
    remote["rows"] = [{"key": [tenant, "evicted"], "value": {"title": "remote"}}]
    _put_local(db, tenant, "kept", {"title": "local"})
    state["down"] = True
    assert await supplemented_prefix(db, CONVERSATIONS, tenant) == [((tenant, "kept"), {"title": "local"})]


async def test_supplemented_get_without_reader(db, tenant):
    assert reader_for(db) is None
    assert await supplemented_get(db, CONVERSATIONS, (tenant, "nope")) is None
    _put_local(db, tenant, "yes", {"title": "local"})
    assert await supplemented_get(db, CONVERSATIONS, (tenant, "yes")) == {"title": "local"}


async def test_supplemented_get_local_hit_skips_round_trip(db, tenant, installed):
    remote, state = installed
    remote["rows"] = [{"key": [tenant, "c"], "value": {"title": "remote"}}]
    _put_local(db, tenant, "c", {"title": "local"})
    assert await supplemented_get(db, CONVERSATIONS, (tenant, "c")) == {"title": "local"}
    assert state["calls"] == 0


async def test_supplemented_get_miss_asks_aggregate_and_tolerates_outage(db, tenant, installed):
    remote, state = installed
    remote["rows"] = [{"key": [tenant, "evicted"], "value": {"title": "remote"}}]
    assert await supplemented_get(db, CONVERSATIONS, (tenant, "evicted")) == {"title": "remote"}
    assert await supplemented_get(db, CONVERSATIONS, (tenant, "absent")) is None
    state["down"] = True
    assert await supplemented_get(db, CONVERSATIONS, (tenant, "evicted")) is None
