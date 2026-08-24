"""End-to-end serve tests for journal memory — the only agent-memory store.

Runs against the shared embedded database (``build_fastapi_app(db=db_conn)``). Two stub adapters
drive the full pipeline: one cuts its own delta (the bring-your-own-agent shape), one hands back
only the full state (the ``init_agent`` function shape — the serve layer prefix-cuts it).
Covered: rows persist atomically with the turn and feed the next one, the serve-side cut appends
entries for append-only producers and checkpoints for history rewriters, a concurrent write
degrades to a checkpoint, and erasure leaves nothing behind. (The cancel path is covered in
test_serve_api's disconnect test.)
"""

from __future__ import annotations

import json

import pytest
from ag_ui.core import RunFinishedEvent, RunStartedEvent
from fastapi.testclient import TestClient
from rb2.core.adapter import AdapterCut, AppCut, MemoryStamp
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.tables import BLOBS, MEMORY_JOURNAL
from rb2.serve.app import build_fastapi_app


class JournalStubAdapter:
    """The bring-your-own-agent shape: each turn cuts its own delta (one canned item)."""

    sdk = "stub"

    def __init__(self) -> None:
        self.seen_memory: list[bytes | None] = []

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        self.seen_memory.append(ctx.memory)
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        prior = json.loads(ctx.memory) if ctx.memory else []
        turn_items = [{"role": "user", "content": f"turn {len(prior)}"}]
        ctx.memory_outcome = AdapterCut(
            full=json.dumps([*prior, *turn_items]).encode(),
            entries=(json.dumps(turn_items).encode(),),
            stamp=MemoryStamp(sdk="stub_family", version="9.9"),
        )
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class WholeStateAdapter:
    """The init_agent function shape: only the full final state, the serve layer cuts the delta.
    ``rewrite=True`` models a consumer function that edits the history it was handed. ``sdk`` is
    per-instance: a conversation is pinned to its first turn's sdk, so the two variants must not
    share one."""

    def __init__(self, rewrite: bool = False, sdk: str = "whole") -> None:
        self.rewrite = rewrite
        self.sdk = sdk

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        prior = json.loads(ctx.memory) if ctx.memory else []
        if self.rewrite and prior:
            prior = [{"role": "system", "content": "rewritten"}, *prior[1:]]
        turn_items = [{"role": "user", "content": f"turn {len(prior)}"}]
        ctx.memory_outcome = AppCut(
            full=json.dumps([*prior, *turn_items]).encode(), stamp=MemoryStamp(sdk=self.sdk, version="1")
        )
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


@pytest.fixture
def journal_client(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={
            "stub": JournalStubAdapter(),
            "whole": WholeStateAdapter(),
            "rewriter": WholeStateAdapter(rewrite=True, sdk="rewriter"),
        },
        db=db_conn,
    )
    with TestClient(app) as client:
        yield client


def _run_payload(thread_id: str, text: str, agent: str = "stub", run_id: str = "run-1") -> dict:
    return {
        "threadId": thread_id,
        "runId": run_id,
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": agent},
    }


def _journal_rows(db_conn, tenant: str, conversation_id: str) -> list[dict]:
    with db_conn.read() as view:
        return [
            {
                "seq": key[2],
                "kind": row["kind"],
                "sdk": row.get("sdk"),
                "sdk_version": row.get("sdk_version"),
                "payload": row["payload"],
            }
            for key, row in view.prefix(MEMORY_JOURNAL, tenant, conversation_id)
        ]


def test_journal_turns_append_entries_and_feed_the_next_turn(journal_client, db_conn, tenant):
    journal_client.post("/agui", json=_run_payload("conv-j", "first"))
    journal_client.post("/agui", json=_run_payload("conv-j", "second", run_id="run-2"))

    rows = _journal_rows(db_conn, tenant, "conv-j")
    assert [(r["seq"], r["kind"]) for r in rows] == [(0, "entry"), (1, "entry")]
    assert {(r["sdk"], r["sdk_version"]) for r in rows} == {("stub_family", "9.9")}  # rows are stamped

    adapter = journal_client.app.state.adapters["stub"]
    assert adapter.seen_memory[0] is None
    assert json.loads(adapter.seen_memory[1]) == [{"role": "user", "content": "turn 0"}]

    # agent memory never touches the blob store
    with db_conn.read() as view:
        assert view.prefix(BLOBS, tenant) == []


def test_whole_state_adapter_gets_the_serve_side_cut(journal_client, db_conn, tenant):
    """A function-shape adapter answers with AppCut: an append-only turn lands as an entry."""
    journal_client.post("/agui", json=_run_payload("conv-w", "first", agent="whole"))
    journal_client.post("/agui", json=_run_payload("conv-w", "second", agent="whole", run_id="run-2"))

    rows = _journal_rows(db_conn, tenant, "conv-w")
    assert [r["kind"] for r in rows] == ["entry", "entry"]
    # the second entry holds ONLY the second turn's item — a real delta, not the full state
    assert json.loads(bytes(rows[1]["payload"])) == [{"role": "user", "content": "turn 1"}]
    materialized, _ = MemoryJournalStore(db_conn).materialize(tenant, "conv-w")
    assert [i["content"] for i in json.loads(materialized)] == ["turn 0", "turn 1"]


def test_whole_state_rewriter_degrades_to_a_checkpoint(journal_client, db_conn, tenant):
    """A function that edits the history it was handed cannot append — the serve-side cut
    detects the rewritten prefix and stores the full state as a checkpoint (correct, just not
    space-saving)."""
    journal_client.post("/agui", json=_run_payload("conv-rw", "first", agent="rewriter"))
    journal_client.post("/agui", json=_run_payload("conv-rw", "second", agent="rewriter", run_id="run-2"))

    rows = _journal_rows(db_conn, tenant, "conv-rw")
    assert [r["kind"] for r in rows] == ["entry", "checkpoint"]  # first turn appends, the rewrite checkpoints
    materialized, _ = MemoryJournalStore(db_conn).materialize(tenant, "conv-rw")
    contents = [i["content"] for i in json.loads(materialized)]
    assert contents == ["rewritten", "turn 1"]  # the rewrite won — last-wins, like any full state


def test_concurrent_head_movement_degrades_to_a_checkpoint(journal_client, db_conn, tenant):
    """Memory loads before the turn lock: if another writer moved the journal head in between,
    appending the delta would concatenate against the wrong base — the persist must write the
    full history as a checkpoint instead (last-wins)."""
    journal_client.post("/agui", json=_run_payload("conv-r", "first"))

    class RacingAdapter(JournalStubAdapter):
        async def _gen(self, ctx):
            async for event in super()._gen(ctx):
                if isinstance(event, RunFinishedEvent):
                    # a "concurrent turn" lands after this run based its delta on the old head —
                    # its own short write transaction on the same database, like any other writer
                    raced = json.dumps([{"role": "user", "content": "raced"}]).encode()
                    MemoryJournalStore(db_conn).append_entry(ctx.tenant_id, ctx.conversation_id, raced)
                yield event

    journal_client.app.state.adapters["stub"] = RacingAdapter()
    journal_client.post("/agui", json=_run_payload("conv-r", "second", run_id="run-2"))

    rows = _journal_rows(db_conn, tenant, "conv-r")
    assert [r["kind"] for r in rows] == ["entry", "entry", "checkpoint"]
    # the checkpoint carries the racing run's full history — last-wins, like a full-state overwrite
    materialized, _ = MemoryJournalStore(db_conn).materialize(tenant, "conv-r")
    contents = [item["content"] for item in json.loads(materialized)]
    assert contents == ["turn 0", "turn 1"]


def test_erasure_leaves_no_journal_rows(journal_client, db_conn, tenant):
    journal_client.post("/agui", json=_run_payload("conv-e", "hello"))
    assert _journal_rows(db_conn, tenant, "conv-e")

    from rb2.history.retention import erase_conversation

    counts = erase_conversation(db_conn, tenant, "conv-e")
    assert counts["memory_journal"] == 1
    assert _journal_rows(db_conn, tenant, "conv-e") == []
