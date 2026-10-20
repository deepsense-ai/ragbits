"""DB round-trip tests for the stores + the aggregate rollups (the old SQL views).

Runs on the shared embedded-database ``db_conn`` fixture. Synthetic native records only — no
agent SDK and no network. Where the old file asserted through ``v_usage``/``v_cost``/... it now
asserts through the ``rb2.history.aggregate`` functions (their Python replacements) or reads
the core tables directly through a read view.
"""

from __future__ import annotations

import pytest
from rb2.core.store import AguiStore
from rb2.history.aggregate import conversation_stats, cost_by_model, overview, transcript
from rb2.history.blobs import RecordBlobStore, make_ref
from rb2.history.stores import ClaudeAgentStore, OpenAIAgentsStore, PydanticAIStore
from rb2.history.stores.base import list_conversations
from rb2.history.tables import BLOBS, CONVERSATIONS, LLM_CALLS, MESSAGES, TURNS


def _turn_rows(db_conn, tenant: str, conversation_id: str | None = None) -> list[tuple[tuple, dict]]:
    with db_conn.read() as view:
        if conversation_id is None:
            return view.prefix(TURNS, tenant)
        return view.prefix(TURNS, tenant, conversation_id)


def _message_rows(db_conn, tenant: str, conversation_id: str) -> list[tuple[tuple, dict]]:
    with db_conn.read() as view:
        return view.prefix(MESSAGES, tenant, conversation_id)


def test_openai_store_roundtrip_and_usage(db_conn, tenant):
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1", title="t")
    written = store.append_items(
        tenant,
        "c1",
        0,
        [
            {"role": "user", "content": "hi"},
            {"type": "message", "role": "assistant", "id": "m1", "content": [{"type": "output_text", "text": "hello"}]},
        ],
    )
    assert written == 2
    store.append_usage(
        tenant, "c1", 0, "gpt-4o-mini", {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "cached_tokens": 0}
    )

    items = store.load_items(tenant, "c1")
    assert len(items) == 2
    assert items[0]["content"] == "hi"

    [(_, row)] = _turn_rows(db_conn, tenant, "c1")
    assert row["sdk"] == "openai_agents"
    assert row["input_tokens"] == 10
    assert row["output_tokens"] == 5
    assert row["model"] == "gpt-4o-mini"


def test_append_only_seq_is_monotonic_across_turns(db_conn, tenant):
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_items(tenant, "c1", 0, [{"role": "user", "content": "a"}])
    store.append_items(tenant, "c1", 1, [{"role": "user", "content": "b"}, {"role": "assistant", "content": "c"}])
    seqs = [key[2] for key, _ in _message_rows(db_conn, tenant, "c1")]
    assert seqs == [0, 1, 2]


def test_pydantic_store_roundtrip(db_conn, tenant):
    store = PydanticAIStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_messages(
        tenant,
        "c1",
        0,
        [
            {"kind": "request", "parts": [{"part_kind": "user-prompt", "content": "hi"}]},
            {
                "kind": "response",
                "model_name": "m",
                "provider_name": "anthropic",
                "parts": [{"part_kind": "text", "content": "yo"}],
            },
        ],
    )
    store.append_usage(tenant, "c1", 0, "anthropic", "m", {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5})
    msgs = store.load_messages(tenant, "c1")
    assert len(msgs) == 2
    assert msgs[1]["kind"] == "response"


def test_claude_store_roundtrip_and_session(db_conn, tenant):
    store = ClaudeAgentStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_messages(
        tenant,
        "c1",
        0,
        [
            {"role": "user", "raw": {"content": "hi", "session_id": "s1"}},
            {
                "role": "assistant",
                "raw": {
                    "content": [{"text": "yo"}],
                    "model": "m",
                    "uuid": "1ec26928-c713-485c-9b48-d1601230d2c5",
                    "message_id": "msg",
                    "session_id": "s1",
                },
            },
            {"role": "result", "raw": {"subtype": "success", "result": "yo", "session_id": "s1"}},
        ],
    )
    store.append_usage(
        tenant,
        "c1",
        0,
        "m",
        {
            "input_tokens": 10,
            "output_tokens": 7,
            "total_tokens": 17,
            "cached_tokens": 0,
            "total_cost_usd": 0.01,
            "session_id": "s1",
        },
    )
    store.set_provider_session_id(tenant, "c1", "s1")
    assert store.get_provider_session_id(tenant, "c1") == "s1"
    assert len(store.load_transcript(tenant, "c1")) == 3


def test_blob_store_dedup_and_get(db_conn, tenant):
    blobs = RecordBlobStore(db_conn)
    ref1 = blobs.put(b"abc", "image/png", tenant_id=tenant)
    ref2 = blobs.put(b"abc", "image/png", tenant_id=tenant)  # identical bytes -> same ref, single row
    assert ref1 == ref2 == make_ref(b"abc")
    data, media_type = blobs.get(ref1, tenant_id=tenant)
    assert data == b"abc"
    assert media_type == "image/png"
    with db_conn.read() as view:
        assert len(view.prefix(BLOBS, tenant, ref1)) == 1


def test_usage_rows_union_all_three_sdks(db_conn, tenant):
    OpenAIAgentsStore(db_conn).ensure_conversation(tenant, "oa")
    OpenAIAgentsStore(db_conn).append_usage(
        tenant, "oa", 0, "gpt-4o-mini", {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    )
    PydanticAIStore(db_conn).append_usage(
        tenant, "pa", 0, "anthropic", "claude-haiku-4-5", {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    )
    ClaudeAgentStore(db_conn).append_usage(
        tenant, "ca", 0, "claude-haiku-4-5", {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    )
    sdks = sorted({row["sdk"] for _, row in _turn_rows(db_conn, tenant)})
    assert sdks == ["claude_agent", "openai_agents", "pydantic_ai"]


def test_list_conversations(db_conn, tenant):
    OpenAIAgentsStore(db_conn).ensure_conversation(tenant, "c1", title="one")
    PydanticAIStore(db_conn).ensure_conversation(tenant, "c2", title="two")
    convs = list_conversations(db_conn, tenant)
    by_id = {c["conversation_id"]: c for c in convs}
    assert by_id["c1"]["sdk"] == "openai_agents"
    assert by_id["c2"]["sdk"] == "pydantic_ai"


def test_ensure_conversation_stores_identity(db_conn, tenant):
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1", user_id="u-1", agent_id="a-1", metadata={"channel": "cli"})
    with db_conn.read() as view:
        row = view.get(CONVERSATIONS, (tenant, "c1"))
    assert row["user_id"] == "u-1"
    assert row["agent_id"] == "a-1"
    assert row["status"] == "active"
    assert row["metadata"] == {"channel": "cli"}


def test_set_status(db_conn, tenant):
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.set_status(tenant, "c1", "completed")
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, (tenant, "c1"))["status"] == "completed"


def test_usage_row_carries_tool_calls_and_latency(db_conn, tenant):
    store = PydanticAIStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_usage(
        tenant,
        "c1",
        0,
        "anthropic",
        "m",
        {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "tool_calls": 3, "latency_ms": 150},
    )
    [(_, row)] = _turn_rows(db_conn, tenant, "c1")
    assert row["tool_calls"] == 3
    assert row["latency_ms"] == 150


def test_conversation_stats(db_conn, tenant):
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1", user_id="u-1", agent_id="a-1")
    store.append_items(
        tenant,
        "c1",
        0,
        [
            {"role": "user", "content": "hi"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hello"}]},
        ],
    )
    store.append_usage(
        tenant, "c1", 0, "gpt-4o-mini", {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "tool_calls": 0}
    )
    store.append_items(
        tenant,
        "c1",
        1,
        [
            {"role": "user", "content": "weather?"},
            {"type": "function_call", "name": "get_weather", "call_id": "c", "id": "fc"},
            {"type": "function_call_output", "call_id": "c", "output": "18C"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "18C"}]},
        ],
    )
    store.append_usage(
        tenant, "c1", 1, "gpt-4o-mini", {"input_tokens": 20, "output_tokens": 8, "total_tokens": 28, "tool_calls": 1}
    )
    store.set_status(tenant, "c1", "completed")

    [row] = conversation_stats(db_conn, tenant)
    assert row["user_id"] == "u-1"
    assert row["agent_id"] == "a-1"
    assert row["status"] == "completed"
    assert row["messages"] == 6
    assert row["turns"] == 2
    assert row["tool_calls"] == 1
    assert row["used_tools"] is True
    assert row["total_tokens"] == 43


def test_conversation_ids_are_tenant_scoped(db_conn, tenant, tenant2):
    """Two tenants may reuse the same conversation_id — each gets its own row and identity."""
    OpenAIAgentsStore(db_conn).ensure_conversation(tenant, "c1", user_id="user-a")
    PydanticAIStore(db_conn).ensure_conversation(tenant2, "c1", user_id="user-b")
    with db_conn.read() as view:
        row_a = view.get(CONVERSATIONS, (tenant, "c1"))
        row_b = view.get(CONVERSATIONS, (tenant2, "c1"))
    assert row_a["user_id"] == "user-a"
    assert row_b["user_id"] == "user-b"
    assert row_a["sdk"] == "openai_agents"
    assert row_b["sdk"] == "pydantic_ai"


def test_blob_dedup_is_per_tenant(db_conn, tenant, tenant2):
    """Identical bytes uploaded by two tenants must be readable by both (no cross-tenant sharing)."""
    blobs = RecordBlobStore(db_conn)
    ref_a = blobs.put(b"shared-bytes", "image/png", tenant_id=tenant)
    ref_b = blobs.put(b"shared-bytes", "image/png", tenant_id=tenant2)
    assert ref_a == ref_b  # content-addressed: same ref
    assert blobs.get(ref_a, tenant_id=tenant)[0] == b"shared-bytes"
    assert blobs.get(ref_b, tenant_id=tenant2)[0] == b"shared-bytes"  # was a KeyError pre-fix


def test_append_items_is_idempotent_on_native_ids(db_conn, tenant):
    """Re-persisting the same turn (retry / double record()) must not double-count items."""
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    items = [
        {"type": "message", "role": "assistant", "id": "msg_1", "content": [{"type": "output_text", "text": "a"}]},
        {"type": "function_call", "name": "t", "call_id": "c", "id": "fc_1"},
    ]
    assert store.append_items(tenant, "c1", 0, items) == 2
    assert store.append_items(tenant, "c1", 0, items) == 0  # duplicates skipped
    assert len(_message_rows(db_conn, tenant, "c1")) == 2


def test_turn_is_atomic(db_conn, tenant):
    """A failure inside store.turn() rolls back every write of the turn."""
    store = OpenAIAgentsStore(db_conn)
    with pytest.raises(RuntimeError, match="boom"):
        with store.turn(tenant, "c1"):
            store.append_items(tenant, "c1", 0, [{"role": "user", "content": "hi"}])
            store.append_usage(tenant, "c1", 0, "m", {"input_tokens": 1, "output_tokens": 1})
            raise RuntimeError("boom mid-persist")
    with db_conn.read() as view:
        assert view.prefix(MESSAGES, tenant) == []
        assert view.prefix(TURNS, tenant) == []
        assert view.get(CONVERSATIONS, (tenant, "c1")) is None  # the registry insert rolled back too


def test_runner_path_turns_carry_no_actor(db_conn, tenant):
    """The runners have no principal in scope, so their turns record no writer —
    None reads as "not attributable to a person", the same as a tombstoned row. Only the serve path,
    which holds a Principal, can attribute one."""
    store = PydanticAIStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_usage(tenant, "c1", 0, "openai", "m", {"input_tokens": 5, "output_tokens": 2})
    # The same store *can* record one when a caller knows it — the runner wrappers just never do.
    store._append_turn(tenant, "c1", 1, "openai", "m", {"input_tokens": 5}, actor_user_id="google_bob")

    rows = [(key[2], row.get("actor_user_id")) for key, row in _turn_rows(db_conn, tenant, "c1")]
    assert rows == [(0, None), (1, "google_bob")]


def test_error_turn_is_recorded_and_counted(db_conn, tenant):
    """A failed turn leaves a status='error' usage row that the rollups count as failed_turns."""
    store = PydanticAIStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_usage(
        tenant, "c1", 0, "openai", "m", {"status": "error", "error": "TimeoutError: boom", "latency_ms": 1200}
    )
    store.append_usage(tenant, "c1", 1, "openai", "m", {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7})

    by_index = {key[2]: row for key, row in _turn_rows(db_conn, tenant, "c1")}
    assert by_index[0]["status"] == "error"
    assert "TimeoutError" in by_index[0]["error"]

    ov = overview(db_conn, tenant)
    assert ov["turns"] == 2
    assert ov["failed_turns"] == 1


def test_llm_calls_and_cost_rollup(db_conn, tenant):
    """Per-call usage priced against model_pricing yields USD; unpriced models yield None, not zero."""
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_llm_calls(
        tenant,
        "c1",
        0,
        [
            {"provider": "openai", "model": "gpt-4o-mini", "input_tokens": 1_000_000, "output_tokens": 1_000_000},
            {"provider": "acme", "model": "unpriced-model", "input_tokens": 10, "output_tokens": 10},
        ],
    )
    rows = cost_by_model(db_conn, tenant)  # sorted cost DESC, None last
    assert [r["model"] for r in rows] == ["gpt-4o-mini", "unpriced-model"]
    assert rows[0]["cost_usd"] == pytest.approx(0.15 + 0.60)  # 1M in + 1M out at list price
    assert rows[1]["cost_usd"] is None  # no pricing row -> visible None, not silent $0


def test_sdk_version_is_stamped(db_conn, tenant):
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_items(tenant, "c1", 0, [{"role": "user", "content": "hi"}], sdk_version="9.9.9")
    [(_, row)] = _message_rows(db_conn, tenant, "c1")
    assert row["sdk_version"] == "9.9.9"


def test_one_table_sdk_discriminator_and_extras(db_conn, tenant):
    """All SDKs land in the same `messages` table, tagged by sdk, with extras denormalised."""
    OpenAIAgentsStore(db_conn).ensure_conversation(tenant, "oa")
    OpenAIAgentsStore(db_conn).append_items(
        tenant, "oa", 0, [{"type": "function_call", "name": "get_weather", "call_id": "c", "id": "fc_9"}]
    )
    PydanticAIStore(db_conn).ensure_conversation(tenant, "pa")
    PydanticAIStore(db_conn).append_messages(
        tenant,
        "pa",
        0,
        [
            {
                "kind": "response",
                "model_name": "m",
                "provider_name": "anthropic",
                "provider_response_id": "r9",
                "parts": [{"part_kind": "text", "content": "yo"}],
            }
        ],
    )
    with db_conn.read() as view:
        rows = sorted((row for _, row in view.prefix(MESSAGES, tenant)), key=lambda r: r["sdk"])
    assert [r["sdk"] for r in rows] == ["openai_agents", "pydantic_ai"]
    assert rows[0]["extras"]["item_type"] == "function_call"
    assert rows[0]["extras"]["tool_name"] == "get_weather"
    assert rows[0]["native_id"] == "fc_9"
    assert rows[1]["role"] == "response"  # codec normalises pydantic 'kind' -> role at write time
    assert rows[1]["provider"] == "anthropic"
    assert rows[1]["native_id"] == "r9"


def test_message_level_agent_id(db_conn, tenant):
    store = OpenAIAgentsStore(db_conn)
    store.ensure_conversation(tenant, "c1", agent_id="triage")
    store.append_items(
        tenant,
        "c1",
        0,
        [
            {"role": "user", "content": "hi"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hello"}]},
        ],
        agent_ids=[None, "billing"],  # user turn has no producing agent; assistant item produced by 'billing'
    )
    rows = [row for _, row in _message_rows(db_conn, tenant, "c1")]
    assert rows[0]["agent_id"] is None
    assert rows[1]["agent_id"] == "billing"

    tagged = [r["agent_id"] for r in transcript(db_conn, tenant, "c1") if r["agent_id"] is not None]
    assert tagged == ["billing"]


def test_report_shows_cost_per_writer_only_when_something_is_attributed(db_conn, tenant, capsys):
    """`print_report` is the only consumer of `turns.actor_user_id`. The section is
    conditional on purpose: a runner-only deployment attributes nothing, and a section holding a
    single "unattributed" row is worse than no section."""
    from rb2.history.aggregate import print_report

    store = PydanticAIStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    # A runner-path turn: no principal, so no writer.
    store.append_usage(tenant, "c1", 0, "openai", "gpt-4o-mini", {"input_tokens": 100, "output_tokens": 0})
    store.append_llm_calls(tenant, "c1", 0, [{"provider": "openai", "model": "gpt-4o-mini", "input_tokens": 100}])

    print_report(db_conn, tenant)
    assert "Cost by writer" not in capsys.readouterr().out

    # Now a served turn, which knows who drove it.
    store._append_turn(tenant, "c1", 1, "openai", "gpt-4o-mini", {"input_tokens": 300}, actor_user_id="google_bob")
    store.append_llm_calls(tenant, "c1", 1, [{"provider": "openai", "model": "gpt-4o-mini", "input_tokens": 300}])

    print_report(db_conn, tenant)
    out = capsys.readouterr().out
    assert "Cost by writer" in out
    assert "google_bob" in out
    assert "(unattributed)" in out  # the runner turn is a named bucket, not a bare "-"


def test_a_null_token_count_from_an_sdk_lands_as_zero_not_as_null(db_conn, tenant):
    """The stored row is what every rollup reads, so the NULL is normalised at the door.

    An SDK that reports ``{"input_tokens": None}`` used to write that None straight through — a row
    the token and cost rollups then had to defend against on every read. They still do (see
    ``test_cost_is_one_rule.py``), but the row itself now matches what ``append_usage``/
    ``append_llm_calls`` document: normalised counts.
    """
    store = PydanticAIStore(db_conn)
    store.ensure_conversation(tenant, "c1")
    store.append_usage(tenant, "c1", 0, "openai", "m", {"input_tokens": None, "output_tokens": None})
    store.append_llm_calls(tenant, "c1", 0, [{"provider": "openai", "model": "m", "input_tokens": None}])

    turn = _turn_rows(db_conn, tenant, "c1")[0][1]
    assert (turn["input_tokens"], turn["output_tokens"]) == (0, 0)
    with db_conn.read() as view:
        call = view.prefix(LLM_CALLS, tenant, "c1")[0][1]
    assert (call["input_tokens"], call["output_tokens"]) == (0, 0)
    # The unmodified report of what the SDK said is still there, in `raw`.
    assert turn["raw"]["input_tokens"] is None


def test_conversation_row_records_the_channel_it_started_in_and_never_changes_it(db_conn, tenant):
    """The first turn's channel lands on the conversation row (like ``sdk``), so a listing can say
    where a conversation came from without opening its turns; a later turn through another channel
    keeps its own row's channel and leaves the conversation's alone. Rows created with no channel —
    a runner's, or older than the field — read ``None``."""
    store = PydanticAIStore(db_conn)
    with store.turn(tenant, "started-in-slack", owner_user_id="alice", channel="slack"):
        pass
    with store.turn(tenant, "started-in-slack", owner_user_id="alice", channel="web"):
        pass
    store.ensure_conversation(tenant, "started-in-web", channel="web")
    store.ensure_conversation(tenant, "no-channel")
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, (tenant, "started-in-slack"))["channel"] == "slack"
        assert view.get(CONVERSATIONS, (tenant, "started-in-web"))["channel"] == "web"
        assert view.get(CONVERSATIONS, (tenant, "no-channel"))["channel"] is None
    by_id = {row["conversation_id"]: row for row in list_conversations(db_conn, tenant)}
    assert by_id["started-in-slack"].get("channel") == "slack"


def test_second_append_to_a_turn_continues_call_index(db_conn, tenant: str) -> None:
    store = AguiStore(db_conn)
    store.append_llm_calls(tenant, "c", 0, [{"model": "m", "input_tokens": 1, "output_tokens": 1}])
    store.append_llm_calls(tenant, "c", 0, [{"model": "m", "input_tokens": 2, "output_tokens": 2}])
    rows = store.llm_calls(tenant, "c")
    assert [(r["turn_index"], r["call_index"], r["input_tokens"]) for r in rows] == [(0, 0, 1), (0, 1, 2)]


def test_append_keeps_purpose_timing_keys(db_conn, tenant: str) -> None:
    store = AguiStore(db_conn)
    store.append_llm_calls(
        tenant,
        "c",
        0,
        [{"model": "m", "purpose": "title", "at": "2026-10-14T10:00:00+00:00", "duration_ms": 812}],
    )
    (row,) = store.llm_calls(tenant, "c")
    assert (row["purpose"], row["at"], row["duration_ms"]) == ("title", "2026-10-14T10:00:00+00:00", 812)


async def test_allm_calls_matches_sync(db_conn, tenant: str) -> None:
    store = AguiStore(db_conn)
    store.append_llm_calls(tenant, "c", 0, [{"model": "m", "purpose": "title"}])
    assert await store.allm_calls(tenant, "c") == store.llm_calls(tenant, "c")
