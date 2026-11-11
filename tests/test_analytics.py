"""Tests for `rb2-analytics`: the fact grains, the scan, and the route.

Three layers, deliberately separated:

- The fact builders are pure, so they are tested against hand-written rows with no database at all.
  That is where the arithmetic that is easy to get quietly wrong lives — an unpriced call that must
  not read as free, a latency that must not be pre-divided, a conversation attribute that must not be
  summed.
- The scan is tested against a real embedded database (the shared ``db``/``tenant`` fixtures), because
  what it has to get right is key prefixes and grouping.
- The route is tested through ``TestClient``, including the denial path — a gate only tested on the
  allow side is not tested.
"""

from __future__ import annotations

import contextlib
import importlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.analytics import extension as analytics_extension
from rb2.analytics import scan
from rb2.analytics.access import SCOPE_ANALYTICS
from rb2.analytics.conversations import ConversationFact, conversation_fact, label_column
from rb2.analytics.seed import AGENTS, seed
from rb2.analytics.turns import TurnFact, turn_facts
from rb2.history import pricing
from rb2.history.tables import CONVERSATIONS, LLM_CALLS, TURN_STATUS_UNHARVESTED, TURNS
from rb2.serve.app import build_fastapi_app
from rb2.serve.launcher import HEADER
from rb2.web import WebChannel

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)


def _turn(**overrides) -> dict:
    """A ``core/turns`` row with the fields the fact builder reads."""
    row = {
        "sdk": "agent",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": None,
        "cached_tokens": None,
        "tool_calls": 1,
        "latency_ms": 500,
        "status": "ok",
        "created_at": NOW,
    }
    row.update(overrides)
    return row


def _conversation(annotations: dict | None = None, **overrides) -> dict:
    row = {
        "sdk": "agent",
        "user_id": "user-1",
        "status": "active",
        "metadata": {"annotations": annotations} if annotations is not None else {},
        "created_at": NOW,
    }
    row.update(overrides)
    return row


def _fact(conversation: dict, turns: list[dict], costs: list[float | None]) -> ConversationFact:
    turn_facts = []
    for index, row in enumerate(turns):
        assigned = costs if index == 0 else []
        known = [cost for cost in assigned if cost is not None]
        latency = row.get("latency_ms")
        turn_facts.append(
            TurnFact(
                tenant_id="t",
                conversation_id="c",
                turn_index=index,
                agent="agent",
                provider=row.get("provider"),
                model=row.get("model"),
                status=row.get("status"),
                created_at=row["created_at"],
                duration_ms=latency,
                source_rows=1,
                failed=int(row.get("status") == "error"),
                unharvested=int(row.get("status") == TURN_STATUS_UNHARVESTED),
                user_messages=0,
                assistant_messages=0,
                messages=0,
                tool_calls=row.get("tool_calls") or 0,
                input_tokens=row.get("input_tokens") or 0,
                output_tokens=row.get("output_tokens") or 0,
                cached_tokens=row.get("cached_tokens") or 0,
                total_tokens=row.get("total_tokens")
                if row.get("total_tokens") is not None
                else (row.get("input_tokens") or 0) + (row.get("output_tokens") or 0),
                billed_calls=len(assigned),
                billed_input_tokens=0,
                billed_output_tokens=0,
                billed_cached_tokens=0,
                billed_cache_write_tokens=0,
                priced_calls=len(known),
                unpriced_calls=len(assigned) - len(known),
                cost_usd=sum(known) if known else None,
                latency_ms_total=latency or 0,
                latency_samples=int(latency is not None),
            )
        )
    return conversation_fact(
        tenant_id="t",
        conversation_id="c",
        conversation=conversation,
        turns=turn_facts,
    )


def test_turn_fact_is_the_single_source_for_usage_cost_messages_and_duration() -> None:
    calls = [
        (
            ("t", "c", 0, 0),
            {
                "provider": "openai",
                "model": "gpt-4o-mini",
                "input_tokens": 80,
                "output_tokens": 20,
                "cached_tokens": 10,
                "cache_write_tokens": 0,
                "created_at": NOW,
                "cost_usd": 0.0000255,
            },
        )
    ]
    events = [
        (("t", "c", 0), {"turn_index": 0, "event_type": "TEXT_MESSAGE_START", "event": {}, "created_at": NOW}),
        (
            ("t", "c", 1),
            {
                "turn_index": 0,
                "event_type": "CUSTOM",
                "event": {"name": "ragbits.user_message"},
                "created_at": NOW,
            },
        ),
        (
            ("t", "c", 2),
            {
                "turn_index": 0,
                "event_type": "ACTIVITY_SNAPSHOT",
                "event": {"activityType": "SUBAGENTS", "content": {"subagents": [{"label": "researcher"}]}},
                "created_at": NOW,
            },
        ),
    ]
    turns, subagents, _ = turn_facts(
        tenant_id="t",
        conversation_id="c",
        agent="agent",
        turn_rows=[(("t", "c", 0, 0), _turn(latency_ms=750))],
        call_rows=calls,
        event_rows=events,
    )

    assert len(turns) == 1
    assert (turns[0].duration_ms, turns[0].messages, turns[0].billed_calls) == (750, 2, 1)
    assert turns[0].cost_usd is not None
    assert [(row.agent, row.subagent) for row in subagents] == [("agent", "researcher")]


def test_a_nested_tool_call_counts_as_a_subagent_and_a_top_level_one_does_not() -> None:
    def display(sequence: int, value: dict) -> tuple:
        event = {"name": "ragbits.tool_display", "value": value}
        return (("t", "c", sequence), {"turn_index": 0, "event_type": "CUSTOM", "event": event, "created_at": NOW})

    _, subagents, _ = turn_facts(
        tenant_id="t",
        conversation_id="c",
        agent="agent",
        turn_rows=[(("t", "c", 0, 0), _turn(latency_ms=750))],
        call_rows=[],
        event_rows=[
            display(0, {"toolCallId": "query", "label": "HubSpot"}),
            display(1, {"toolCallId": "inner", "label": "HubSpot: Search objects", "parentToolCallId": "query"}),
        ],
    )

    assert [row.subagent for row in subagents] == ["HubSpot: Search objects"]


def test_a_call_without_a_valid_timestamp_is_unpriced_not_fatal() -> None:
    calls = [
        (
            ("t", "c", 0, 0),
            {
                "provider": "openai",
                "model": "gpt-4o-mini",
                "input_tokens": 80,
                "output_tokens": 20,
                "created_at": "malformed",
            },
        )
    ]
    turns, _, _ = turn_facts(
        tenant_id="t",
        conversation_id="c",
        agent="agent",
        turn_rows=[(("t", "c", 0, 0), _turn())],
        call_rows=calls,
        event_rows=[],
    )

    assert (turns[0].billed_calls, turns[0].priced_calls, turns[0].unpriced_calls) == (1, 0, 1)
    assert turns[0].cost_usd is None


# --- the conversation grain: additive measures ----------------------------------------------------


def test_measures_sum_across_turns() -> None:
    fact = _fact(_conversation(), [_turn(), _turn(input_tokens=50, output_tokens=5, tool_calls=2)], [])
    assert (fact.turns, fact.input_tokens, fact.output_tokens, fact.tool_calls) == (2, 150, 25, 3)
    # total_tokens is NULL on both rows, so it falls back to input + output per row.
    assert fact.total_tokens == 175


def test_total_tokens_prefers_the_stored_value_over_the_sum() -> None:
    """``COALESCE(total_tokens, input + output)``: a provider that reports a total including tokens it
    does not itemize must not have that total silently recomputed away."""
    fact = _fact(_conversation(), [_turn(total_tokens=999)], [])
    assert fact.total_tokens == 999


def test_failed_turns_are_counted_not_dropped() -> None:
    fact = _fact(_conversation(), [_turn(), _turn(status="error")], [])
    assert (fact.turns, fact.failed_turns) == (2, 1)


# --- cost: unpriced is not free -------------------------------------------------------------------


def test_an_unpriced_call_is_not_a_free_call() -> None:
    """A conversation whose every call is unpriced reports ``None``, never ``0.0`` — the distinction
    between "spent nothing" and "we do not know what this cost"."""
    fact = _fact(_conversation(), [_turn()], [None, None])
    assert fact.cost_usd is None
    assert (fact.llm_calls, fact.priced_calls, fact.unpriced_calls) == (2, 0, 2)


def test_a_partly_priced_conversation_sums_what_is_known_and_says_what_is_not() -> None:
    fact = _fact(_conversation(), [_turn()], [0.25, None, 0.75])
    assert fact.cost_usd == pytest.approx(1.0)
    assert (fact.priced_calls, fact.unpriced_calls) == (2, 1)


def test_a_conversation_with_no_calls_has_unknown_rather_than_zero_cost() -> None:
    fact = _fact(_conversation(), [_turn()], [])
    assert fact.cost_usd is None
    assert fact.llm_calls == 0


# --- latency: a rate is two numbers ---------------------------------------------------------------


def test_latency_ships_as_numerator_and_denominator() -> None:
    """Not a mean. A pivot engine sums columns, so ``SUM(total) / SUM(samples)`` is correct at any
    grouping — while a stored per-conversation mean could only be averaged again."""
    fact = _fact(_conversation(), [_turn(latency_ms=100), _turn(latency_ms=300)], [])
    assert (fact.latency_ms_total, fact.latency_samples) == (400, 2)
    assert not hasattr(fact, "avg_latency_ms")


def test_turns_without_a_latency_do_not_inflate_the_denominator() -> None:
    fact = _fact(_conversation(), [_turn(latency_ms=100), _turn(latency_ms=None)], [])
    assert (fact.latency_ms_total, fact.latency_samples) == (100, 1)


def test_a_weighted_mean_over_two_conversations_beats_averaging_their_means() -> None:
    """The concrete reason the two columns are kept apart: the naive average of two per-conversation
    means is a different — wrong — number whenever they did different amounts of work."""
    busy = _fact(_conversation(), [_turn(latency_ms=1000) for _ in range(9)], [])
    quiet = _fact(_conversation(), [_turn(latency_ms=100)], [])
    weighted = (busy.latency_ms_total + quiet.latency_ms_total) / (busy.latency_samples + quiet.latency_samples)
    naive = ((busy.latency_ms_total / busy.latency_samples) + (quiet.latency_ms_total / quiet.latency_samples)) / 2
    assert weighted == pytest.approx(910.0)
    assert naive == pytest.approx(550.0)


# --- provider and model: single value or nothing ---------------------------------------------------


def test_a_single_model_conversation_names_it() -> None:
    fact = _fact(_conversation(), [_turn(), _turn()], [])
    assert (fact.provider, fact.model, fact.providers, fact.models) == ("openai", "gpt-4o-mini", 1, 1)


def test_a_mixed_model_conversation_names_none_rather_than_inventing_a_dominant_one() -> None:
    fact = _fact(_conversation(), [_turn(), _turn(model="gpt-4o")], [])
    assert fact.model is None
    assert fact.models == 2


# --- annotations flattened to columns -------------------------------------------------------------


def test_each_dimensions_primary_label_becomes_a_column() -> None:
    fact = _fact(
        _conversation({"topic": {"main": "billing", "additional": [], "seen": ["billing"], "turn_index": 0}}),
        [_turn()],
        [],
    )
    assert fact.main_labels == {"topic": "billing"}
    assert fact.as_row()[label_column("topic")] == "billing"
    assert (fact.dimensions, fact.labels, fact.dropped_labels, fact.annotated) == (1, 1, 0, 1)


def test_labels_the_conversation_dropped_are_counted_apart_from_the_ones_it_carries() -> None:
    fact = _fact(
        _conversation(
            {
                "topic": {
                    "main": "billing",
                    "additional": ["refunds"],
                    "seen": ["billing", "refunds", "shipping"],
                    "turn_index": 0,
                }
            }
        ),
        [_turn()],
        [],
    )
    assert (fact.labels, fact.dropped_labels) == (2, 1)


def test_every_row_carries_every_column_so_a_columnar_engine_sees_one_schema() -> None:
    """A ragged first row would make the engine infer a table without the missing columns, dropping
    them for every row after it."""
    with_topic = _fact(_conversation({"topic": {"main": "billing", "seen": ["billing"], "turn_index": 0}}), [], [])
    without = _fact(_conversation(), [], [])
    dimensions = ("language", "topic")
    assert set(with_topic.as_row(dimensions=dimensions)) == set(without.as_row(dimensions=dimensions))
    assert without.as_row(dimensions=dimensions)[label_column("topic")] is None


def test_spend_is_absent_from_the_annotation_grain() -> None:
    """The whole reason there are two tables: a conversation with three dimensions has three-plus
    annotation rows, so a cost column there would be summed three times over."""
    from rb2.analytics.facts import Fact

    assert not {"cost_usd", "input_tokens", "total_tokens"} & set(Fact.__dataclass_fields__)


# --- gravestones and empty conversations ----------------------------------------------------------


def test_an_erased_conversation_still_reports_the_money_it_spent() -> None:
    """An erase nulls ``metadata``, so the labels are gone — but the spend happened, and hiding the
    row would make this table's totals disagree with what was actually paid."""
    fact = _fact(_conversation(metadata=None), [_turn()], [0.5])
    assert (fact.annotated, fact.dimensions, fact.labels) == (0, 0, 0)
    assert fact.cost_usd == pytest.approx(0.5)
    assert fact.main_labels == {}


def test_a_conversation_with_no_turns_has_no_duration_and_no_last_activity() -> None:
    fact = _fact(_conversation(), [], [])
    assert (fact.turns, fact.duration_seconds, fact.last_activity_at) == (0, 0, None)


def test_duration_spans_the_conversation_start_to_its_last_turn() -> None:
    fact = _fact(_conversation(), [_turn(created_at=NOW + timedelta(minutes=5))], [])
    assert fact.duration_seconds == 300
    assert fact.last_activity_at == NOW + timedelta(minutes=5)


# --- the scan, against a real database ------------------------------------------------------------


def test_the_scan_produces_both_grains(db, tenant) -> None:
    seed(db, tenant_id=tenant, conversations=25, days=7, now=NOW)
    result = scan(db, tenant)

    assert result.stats.total_conversations == 25
    assert len(result.conversations) == 25
    assert result.stats.annotated_conversations == sum(f.annotated for f in result.conversations)
    assert result.stats.annotation_facts == len(result.annotations)
    # The seeder writes three dimensions, so both grains must agree on the column set.
    assert set(result.dimensions) == {"language", "sensitive", "topic"}


def test_the_seed_can_match_a_projects_registered_agents(db, tenant) -> None:
    seed(db, tenant_id=tenant, conversations=5, days=2, now=NOW, agents=["classifier"])

    assert {fact.agent for fact in scan(db, tenant).conversations} == {"classifier"}


def test_chunk_boundaries_do_not_change_the_scan(db, tenant, monkeypatch) -> None:
    seed(db, tenant_id=tenant, conversations=25, days=7, now=NOW)
    expected = scan(db, tenant)
    scan_module = importlib.import_module("rb2.analytics.scan")
    monkeypatch.setattr(scan_module, "SCAN_CHUNK_SIZE", 3)

    actual = scan_module.scan(db, tenant)

    assert actual.stats.as_dict() == expected.stats.as_dict()
    assert actual.summary == expected.summary
    assert [fact.as_row(dimensions=actual.dimensions) for fact in actual.conversations] == [
        fact.as_row(dimensions=expected.dimensions) for fact in expected.conversations
    ]
    assert [fact.as_row() for fact in actual.annotations] == [fact.as_row() for fact in expected.annotations]


def test_the_seed_carries_the_litellm_snapshot() -> None:
    assert len(pricing.MODEL_PRICING) > 1000
    assert all(
        0 < row.input_usd_per_mtok <= 1000 and 0 < row.output_usd_per_mtok <= 1000 for row in pricing.MODEL_PRICING
    )
    versions = {(row.provider, row.model, row.effective_from) for row in pricing.MODEL_PRICING}
    assert len(versions) == len(pricing.MODEL_PRICING)


def test_the_scan_prices_calls_and_leaves_the_unpriceable_visible(db, tenant) -> None:
    """Cross-checks the money against core's own rollup over the same rows.

    The per-call pricing rule is now shared (``pricing.call_row_cost_usd``), so what this proves is
    that the two *rollups* — this scan's per-turn fold and the report's group-by-model — arrive at
    the same total from the same rows. The rule itself, and the two readers' agreement on rows the
    seeder never writes, are pinned in ``test_cost_is_one_rule.py``."""
    from rb2.history.aggregate import cost_by_model

    seed(db, tenant_id=tenant, conversations=40, days=7, now=NOW)
    result = scan(db, tenant)

    mine = sum(f.cost_usd for f in result.conversations if f.cost_usd is not None)
    theirs = sum(row["cost_usd"] for row in cost_by_model(db, tenant) if row["cost_usd"] is not None)
    assert mine == pytest.approx(theirs)
    assert sum(f.llm_calls for f in result.conversations) == sum(row["calls"] for row in cost_by_model(db, tenant))
    # The seeder deliberately includes a model with no price row.
    assert sum(f.unpriced_calls for f in result.conversations) > 0


def test_the_scan_sees_only_its_own_tenant(db, tenant, tenant2) -> None:
    seed(db, tenant_id=tenant, conversations=6, days=3, now=NOW)
    seed(db, tenant_id=tenant2, conversations=11, days=3, now=NOW)

    assert scan(db, tenant).stats.total_conversations == 6
    assert scan(db, tenant2).stats.total_conversations == 11
    assert {f.tenant_id for f in scan(db, tenant).conversations} == {tenant}


def test_an_annotations_timestamp_comes_from_the_turn_that_stamped_it(db, tenant) -> None:
    """The recovery the whole feature rests on: the stored record has no timestamp, but it names a
    turn index, and that turn has a ``created_at``."""
    from rb2.history.tables import CONVERSATIONS, TURNS

    stamped_at = NOW - timedelta(hours=3)
    with db.write_sync() as txn:
        txn.put(TURNS, (tenant, "c1", 0, 0), _turn(created_at=NOW - timedelta(hours=9)))
        txn.put(TURNS, (tenant, "c1", 1, 0), _turn(created_at=stamped_at))
        txn.put(
            CONVERSATIONS,
            (tenant, "c1"),
            _conversation({"topic": {"main": "billing", "seen": ["billing"], "turn_index": 1}}),
        )

    facts = scan(db, tenant).annotations
    assert [f.at for f in facts] == [stamped_at]
    assert facts[0].time_exact is True


def test_a_dropped_label_is_dated_inexactly_and_counted(db, tenant) -> None:
    """A label surviving only in ``seen`` was written by a turn that has been overwritten, so its own
    time is unknowable. It carries the dimension's last-write time, flagged."""
    from rb2.history.tables import CONVERSATIONS, TURNS

    with db.write_sync() as txn:
        txn.put(TURNS, (tenant, "c2", 0, 0), _turn())
        txn.put(
            CONVERSATIONS,
            (tenant, "c2"),
            _conversation({"topic": {"main": "billing", "seen": ["billing", "shipping"], "turn_index": 0}}),
        )

    result = scan(db, tenant)
    by_role = {f.role: f for f in result.annotations}
    assert by_role["seen_only"].label == "shipping"
    assert by_role["seen_only"].time_exact is False
    assert by_role["main"].time_exact is True
    assert result.stats.inexact_time_facts == 1


def test_the_scan_splits_a_turns_spend_by_call_purpose(db, tenant) -> None:
    call = {"provider": "openai", "model": "gpt-4o-mini", "input_tokens": 10, "output_tokens": 2, "created_at": NOW}
    with db.write_sync() as txn:
        txn.put(CONVERSATIONS, (tenant, "c3"), _conversation())
        txn.put(TURNS, (tenant, "c3", 0, 0), _turn())
        txn.put(LLM_CALLS, (tenant, "c3", 0, 0), {**call, "cost_usd": 0.5})
        txn.put(LLM_CALLS, (tenant, "c3", 0, 1), {**call, "purpose": "title", "cost_usd": None})
        txn.put(LLM_CALLS, (tenant, "c3", 0, 2), {**call, "agent_id": "compaction", "cost_usd": 0.1})

    spend = {fact.purpose: fact for fact in scan(db, tenant).spend}

    assert set(spend) == {"answer", "title", "compaction"}
    assert (spend["compaction"].calls, spend["compaction"].cost_usd) == (1, 0.1)
    assert (spend["answer"].calls, spend["answer"].input_tokens, spend["answer"].cost_usd) == (1, 10, 0.5)
    assert (spend["title"].unpriced_calls, spend["title"].cost_usd) == (1, None)


def test_the_row_cap_bounds_all_returned_fact_tables_and_keeps_conversations_complete(db, tenant) -> None:
    seed(db, tenant_id=tenant, conversations=20, days=3, now=NOW)
    result = scan(db, tenant, limit=25)
    returned_rows = (
        len(result.conversations)
        + len(result.turns)
        + len(result.annotations)
        + len(result.subagents)
        + len(result.spend)
    )

    assert 0 < returned_rows <= 25
    assert result.stats.returned_rows == returned_rows
    assert result.stats.truncated is True
    assert result.stats.scanned_conversations == 20
    assert result.stats.returned_conversations < 20
    for conversation in result.conversations:
        key = (conversation.tenant_id, conversation.conversation_id)
        assert conversation.turns == sum((turn.tenant_id, turn.conversation_id) == key for turn in result.turns)
        assert conversation.labels + conversation.dropped_labels == sum(
            (fact.tenant_id, fact.conversation_id) == key for fact in result.annotations
        )
    # The cap applies only to returned rows; the summary still describes the whole population.
    assert result.stats.total_conversations == 20
    assert result.summary["annotated_conversations"] == result.stats.annotated_conversations
    assert result.summary["annotated_share"] == pytest.approx(
        result.stats.annotated_conversations / result.stats.total_conversations
    )


def test_a_cancelled_scan_stops_before_reading_the_tenant(db, tenant, monkeypatch) -> None:
    seed(db, tenant_id=tenant, conversations=20, days=3, now=NOW)

    from rb2.db import ReadView

    reads = 0
    original = ReadView.range

    def counted_range(self, *args, **kwargs):
        nonlocal reads
        reads += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ReadView, "range", counted_range)
    result = scan(db, tenant, cancelled=lambda: True)

    assert reads == 0
    assert result.stats.stop_reason == "cancelled"
    assert result.stats.summary_complete is False
    assert result.stats.total_conversations is None


def test_a_zero_deadline_stops_before_materialising_the_tenant(db, tenant, monkeypatch) -> None:
    seed(db, tenant_id=tenant, conversations=20, days=3, now=NOW)

    from rb2.db import ReadView

    reads = 0
    original = ReadView.range

    def counted_range(self, *args, **kwargs):
        nonlocal reads
        reads += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ReadView, "range", counted_range)
    result = scan(db, tenant, deadline_seconds=0)

    assert reads == 0
    assert result.stats.stop_reason == "deadline"
    assert result.stats.summary_complete is False
    assert result.stats.total_conversations is None


def test_an_untouched_tenant_scans_to_empty_rather_than_failing(db, tenant) -> None:
    result = scan(db, tenant)
    assert (result.conversations, result.annotations, result.dimensions) == ([], [], ())
    assert result.stats.total_conversations == 0
    assert result.stats.truncated is False


# --- the route ------------------------------------------------------------------------------------


@contextlib.contextmanager
def _client(
    db,
    monkeypatch,
    *,
    launched: bool = True,
    signed: bool = True,
    host: str = "127.0.0.1",
    agents: list[str] | None = None,
):
    """The analytics extension mounted on an app, called the way its launcher calls it.

    ``launched`` decides whether a launcher started this project at all (its public key and instance
    id in the environment); ``signed`` whether the client presents a token. Every request the
    resulting client makes carries one by default, because that is the only way these routes answer.
    """
    stub = Launcher()
    monkeypatch.setenv("RAGBITS_LAUNCHER", "1" if launched else "0")
    if launched:
        monkeypatch.setenv("RAGBITS_LAUNCHER_PUBLIC_KEY", stub.public_key)
        monkeypatch.setenv("RAGBITS_INSTANCE_ID", stub.instance)
    else:
        monkeypatch.delenv("RAGBITS_LAUNCHER_PUBLIC_KEY", raising=False)
        monkeypatch.delenv("RAGBITS_INSTANCE_ID", raising=False)
    extension = analytics_extension()
    assert extension.configure is not None
    registered = AGENTS if agents is None else agents
    extension.configure(SimpleNamespace(agents=lambda: {agent: object() for agent in registered}))
    app = build_fastapi_app(adapters={}, db=db, extensions={"web": WebChannel().extension(), "analytics": extension})
    headers = stub.headers(SCOPE_ANALYTICS) if signed else {}
    with TestClient(app, client=(host, 5000), headers=headers) as client:
        yield client


def test_the_route_refuses_a_call_the_launcher_did_not_sign(db, monkeypatch) -> None:
    with _client(db, monkeypatch, signed=False) as client:
        assert client.get("/api/analytics/facts").status_code == 401
        assert client.get("/api/analytics/pulse").status_code == 401


def test_the_route_refuses_a_process_no_launcher_started(db, monkeypatch) -> None:
    """No public key, so nothing can be verified — and the marker alone buys nothing."""
    with _client(db, monkeypatch, launched=False) as client:
        assert client.get("/api/analytics/facts").status_code == 401


def test_a_signed_call_is_served_wherever_it_comes_from(db, monkeypatch) -> None:
    """The change this replaced a loopback check with.

    A remote peer used to be refused, which measured the wrong hop — the launcher's proxy connection
    to this server, not the browser that reached the launcher — so it refused a launcher on another
    host while admitting anyone who could reach a non-loopback launcher. The signature is what is
    asked now, and it is the same answer from either side of the network.
    """
    with _client(db, monkeypatch, host="203.0.113.7") as client:
        assert client.get("/api/analytics/facts").status_code == 200


def test_the_route_refuses_a_token_for_another_instance(db, monkeypatch) -> None:
    """Every instance this launcher started holds the same public key; only the audience differs."""
    with _client(db, monkeypatch, signed=False) as client:
        sibling = Launcher().mint(SCOPE_ANALYTICS)
        assert client.get("/api/analytics/facts", headers={HEADER: sibling}).status_code == 401


def test_the_feature_does_not_announce_a_panel_outside_the_launcher(db, monkeypatch) -> None:
    with _client(db, monkeypatch, launched=False) as client:
        assert client.get("/api/config").json()["features"]["analytics"] == {}


def test_the_route_returns_all_tables_for_the_project(db, tenant, monkeypatch) -> None:
    before = scan(db, agents=AGENTS).stats.total_conversations or 0
    seed(db, tenant_id=tenant, conversations=12, days=5, now=NOW)
    with _client(db, monkeypatch) as client:
        response = client.get("/api/analytics/facts")
    assert response.status_code == 200
    body = response.json()

    assert body["scope"]["all_tenants"] is True
    assert body["stats"]["total_conversations"] == before + 12
    assert len(body["conversations"]) == before + 12
    assert body["turns"]
    assert body["annotations"]
    assert body["label_columns"] == [label_column(d) for d in body["dimensions"]]


def test_the_route_serves_flat_rows_a_pivot_engine_can_load(db, tenant, monkeypatch) -> None:
    """No nested objects anywhere in a row: a columnar engine cannot group by a field inside a map."""
    seed(db, tenant_id=tenant, conversations=5, days=2, now=NOW)
    with _client(db, monkeypatch) as client:
        body = client.get("/api/analytics/facts").json()

    for table in ("conversations", "turns", "annotations", "subagents", "spend"):
        for row in body[table]:
            assert all(not isinstance(value, dict | list) for value in row.values()), row
        if body[table]:
            assert len({tuple(sorted(row)) for row in body[table]}) == 1


def test_the_routes_summary_describes_the_whole_scan_not_the_returned_rows(db, tenant, monkeypatch) -> None:
    """``limit`` truncates the table; a coverage rate computed from truncated rows would describe a
    sample as though it were the population, so the summary is computed before the cap."""
    before = scan(db, agents=AGENTS).stats.total_conversations or 0
    seed(db, tenant_id=tenant, conversations=30, days=5, now=NOW)
    with _client(db, monkeypatch) as client:
        body = client.get("/api/analytics/facts", params={"limit": 40}).json()

    assert 0 < body["stats"]["returned_rows"] <= 40
    assert body["stats"]["truncated"] is True
    assert body["stats"]["scanned_conversations"] == before + 30
    assert body["stats"]["returned_conversations"] == len(body["conversations"])
    assert body["summary"]["complete"] is True
    assert body["summary"]["total_conversations"] == before + 30


def test_the_route_rejects_a_limit_outside_its_bounds(db, tenant, monkeypatch) -> None:
    with _client(db, monkeypatch) as client:
        assert client.get("/api/analytics/facts", params={"limit": 0}).status_code == 422
        assert client.get("/api/analytics/facts", params={"limit": 10_000_000}).status_code == 422


def test_the_route_combines_every_tenant_in_the_project(db, tenant, tenant2, monkeypatch) -> None:
    before = scan(db, agents=AGENTS).stats.total_conversations or 0
    seed(db, tenant_id=tenant, conversations=4, days=3, now=NOW)
    seed(db, tenant_id=tenant2, conversations=9, days=3, now=NOW)
    with _client(db, monkeypatch) as client:
        body = client.get("/api/analytics/facts").json()
    assert body["stats"]["total_conversations"] == before + 13
    assert {tenant, tenant2} <= {row["tenant_id"] for row in body["conversations"]}


def test_the_route_exposes_nothing_when_the_project_registers_no_agents(db, tenant, monkeypatch) -> None:
    seed(db, tenant_id=tenant, conversations=4, days=3, now=NOW)
    with _client(db, monkeypatch, agents=[]) as client:
        body = client.get("/api/analytics/facts").json()

    assert body["scope"]["agents"] == []
    assert body["stats"]["total_conversations"] == 0
    assert body["conversations"] == []


def test_the_feature_announces_its_panel_in_the_public_config(db, tenant, monkeypatch) -> None:
    """How the launcher's dashboard learns this agent can answer, and where. Capability data only —
    /api/config is public and unauthenticated, so not a single number crosses it."""
    with _client(db, monkeypatch) as client:
        config = client.get("/api/config").json()
    assert config["features"]["analytics"]["panel"]["endpoint"] == "/api/analytics/facts"
    assert config["features"]["analytics"]["pulse"]["endpoint"] == "/api/analytics/pulse"
    # Not a chat plugin: the dashboard is a separate page the launcher serves, so this extension ships
    # no `ui_dir` and must not appear in the chat bundle's plugin list.
    assert "analytics" not in config["ui"]["plugins"]


def _pulse_turn(
    *,
    agent: str = "agent",
    created_at: datetime,
    conversation_id: str = "c",
    total_tokens: int = 10,
    failed: int = 0,
    status: str | None = "ok",
) -> TurnFact:
    return TurnFact(
        tenant_id="t",
        conversation_id=conversation_id,
        turn_index=0,
        agent=agent,
        provider=None,
        model=None,
        status=status,
        created_at=created_at,
        duration_ms=None,
        source_rows=1,
        failed=failed,
        unharvested=0,
        user_messages=1,
        assistant_messages=1,
        messages=2,
        tool_calls=0,
        input_tokens=total_tokens,
        output_tokens=0,
        cached_tokens=0,
        total_tokens=total_tokens,
        billed_calls=0,
        billed_input_tokens=0,
        billed_output_tokens=0,
        billed_cached_tokens=0,
        billed_cache_write_tokens=0,
        priced_calls=0,
        unpriced_calls=0,
        cost_usd=None,
        latency_ms_total=0,
        latency_samples=0,
    )


def test_the_pulse_buckets_the_last_hour_and_leaves_the_rest_out() -> None:
    from rb2.analytics.pulse import pulse_payload
    from rb2.analytics.scan import ScanResult

    result = ScanResult(
        turns=[
            _pulse_turn(created_at=NOW - timedelta(minutes=2), total_tokens=7),
            _pulse_turn(created_at=NOW - timedelta(minutes=7), total_tokens=3),
            _pulse_turn(created_at=NOW - timedelta(minutes=61), total_tokens=100),
            _pulse_turn(created_at=NOW + timedelta(minutes=5), total_tokens=100),
        ],
        totals={"conversations": 1, "turns": 4, "total_tokens": 210, "cost_usd": None, "complete": True},
    )
    payload = pulse_payload(result, now=NOW)

    assert len(payload["buckets"]) == 12
    assert payload["window_totals"] == {"turns": 2, "total_tokens": 10, "failed_turns": 0}
    assert sum(bucket["turns"] for bucket in payload["buckets"]) == 2
    # now-2min lands in the last five-minute bucket, now-7min in the one before it.
    assert payload["buckets"][-1] == {"start": (NOW - timedelta(minutes=5)).isoformat(), "turns": 1, "total_tokens": 7}
    assert payload["buckets"][-2]["turns"] == 1
    # Project totals pass through the scan's fold untouched — the window never rewrites them.
    assert payload["totals"]["turns"] == 4
    assert payload["exact"] is True


def test_the_pulse_names_each_agents_latest_turn_even_outside_the_window() -> None:
    from rb2.analytics.pulse import pulse_payload
    from rb2.analytics.scan import ScanResult

    result = ScanResult(
        turns=[
            _pulse_turn(agent="billing", created_at=NOW - timedelta(days=2), conversation_id="old"),
            _pulse_turn(agent="support", created_at=NOW - timedelta(minutes=30), conversation_id="s1"),
            _pulse_turn(agent="support", created_at=NOW - timedelta(minutes=3), conversation_id="s2"),
        ]
    )
    payload = pulse_payload(result, now=NOW)

    assert [(entry["agent"], entry["conversation_id"]) for entry in payload["recent"]] == [
        ("support", "s2"),
        ("billing", "old"),
    ]
    assert payload["recent"][0]["at"] == (NOW - timedelta(minutes=3)).isoformat()


def test_a_truncated_scan_marks_the_pulse_inexact() -> None:
    """A capped scan retained only some turn rows, so the series may undercount — the payload must
    say so instead of presenting a sample as the population."""
    from rb2.analytics.pulse import pulse_payload
    from rb2.analytics.scan import ScanResult, ScanStats

    result = ScanResult(stats=ScanStats(truncated=True))
    assert pulse_payload(result, now=NOW)["exact"] is False


def test_the_pulse_route_serves_the_card_rollup(db, tenant, monkeypatch) -> None:
    before = scan(db, agents=AGENTS).totals.get("conversations", 0)
    seed(db, tenant_id=tenant, conversations=6, days=2, now=NOW)
    with _client(db, monkeypatch) as client:
        response = client.get("/api/analytics/pulse")
    assert response.status_code == 200
    body = response.json()

    assert body["totals"]["conversations"] == before + 6
    assert body["totals"]["turns"] > 0
    assert len(body["buckets"]) == 12
    assert body["window"] == {
        "minutes": 60,
        "bucket_minutes": 5,
        "start": body["window"]["start"],
        "end": body["generated_at"],
    }
    assert {entry["agent"] for entry in body["recent"]} <= set(AGENTS)
    assert body["exact"] is True
    # A rollup, not a fact dump: none of the four tables crosses this route.
    assert not any(key in body for key in ("conversations", "turns", "annotations", "subagents"))


def test_an_unharvested_turn_is_counted_apart_from_a_failed_one() -> None:
    """A turn the adapter could harvest nothing for gets its own counter, not `failed`.

    The reply was delivered and the user saw it, so folding it into `failed` would report a failed
    turn for an exchange that looked fine — and would change the meaning of a metric dashboards
    already read. It has no `llm_calls`, so `cost_usd` stays honestly None rather than $0, and it is
    invisible in both the priced and unpriced counters; `unharvested` is the only thing that says
    the exchange was lost.
    """
    turns, _, _ = turn_facts(
        tenant_id="t",
        conversation_id="c",
        agent="agent",
        turn_rows=[(("t", "c", 0, 0), _turn(status=TURN_STATUS_UNHARVESTED, provider=None, model=None))],
        call_rows=[],
        event_rows=[],
    )

    assert len(turns) == 1
    assert (turns[0].unharvested, turns[0].failed) == (1, 0)
    assert turns[0].cost_usd is None  # unknown, not zero
    assert (turns[0].priced_calls, turns[0].unpriced_calls) == (0, 0)

    fact = conversation_fact(tenant_id="t", conversation_id="c", conversation=_conversation(), turns=turns)
    assert (fact.unharvested_turns, fact.failed_turns) == (1, 0)
    assert fact.turns == 1  # still a real turn — it happened and the user saw it
