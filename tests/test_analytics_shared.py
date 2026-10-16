"""Frozen Python-reference fixtures cross both storage adapters and the shared Rust calculation.

scan.json was captured before deleting the Python calculation implementation. Rust tests load the
same file through the launcher's SQLite aggregate adapter, including the retained-row limits.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rb2.analytics.aggregate import SummaryAccumulator
from rb2.analytics.project import ProjectAccumulator
from rb2.analytics.pulse import pulse_payload
from rb2.analytics.router import _payload
from rb2.analytics.scan import scan
from rb2.db import Database, ReadView, apply_schemas
from rb2.history import pricing
from rb2.history.tables import CONVERSATIONS, TURNS

FIXTURE = Path(__file__).parents[1] / "core/rb2-db/analytics/fixtures/scan.json"


def _date_rows(items):
    for item in items:
        row = dict(item["value"])
        at = row.get("created_at")
        if isinstance(at, str) and "T" in at:
            row["created_at"] = datetime.fromisoformat(at)
        yield tuple(item["key"]), row


def test_python_storage_adapter_matches_frozen_reference(tmp_path, monkeypatch):
    from rb2.core.schemas import installed_schemas

    fixture = json.loads(FIXTURE.read_text())
    db = Database.open(tmp_path / "shared.redb")
    apply_schemas(db, installed_schemas())
    with db.write_sync() as txn:
        for table, items in fixture["rows"].items():
            for key, row in _date_rows(items):
                txn.put("core/" + table, key, row)
    # Force every keyspace through page transitions, including inside a conversation and turn.
    import importlib

    monkeypatch.setattr(importlib.import_module("rb2.analytics.scan"), "SCAN_CHUNK_SIZE", 1)
    for case in fixture["cases"]:
        result = scan(db, limit=case["limit"])
        assert _payload(result, ["agent", "empty", "second"], case["limit"]) == case["facts"]
        assert pulse_payload(result, now=datetime.fromisoformat(fixture["now"])) == case["pulse"]
    # The public incremental interfaces use the same arithmetic as the complete scan.
    result = scan(db)
    project, summary = ProjectAccumulator(), SummaryAccumulator()
    for fact in result.conversations:
        project.add(fact)
    for fact in result.annotations:
        summary.add(fact)
    assert project.as_dict(complete=True) == result.totals
    assert summary.as_dict(total_conversations=len(result.conversations)) == result.summary
    assert [fact.tenant_id for fact in scan(db, "b").conversations] == ["b", "b"]
    assert [fact.agent for fact in scan(db, agents=["second"]).conversations] == ["second"]


def test_runtime_pricing_versions_overrides_and_identity(monkeypatch):
    now = datetime(2026, 8, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(pricing, "MODEL_PRICING", list(pricing.MODEL_PRICING))
    initial = pricing.ModelPrice("custom", "model", now - timedelta(days=1), 2, 3)
    future = pricing.ModelPrice("custom", "model", now + timedelta(days=1), 100, 100)
    pricing.register_pricing([initial, future])
    assert pricing.resolve_price("custom", "model", now) is initial
    replacement = pricing.ModelPrice("custom", "model", initial.effective_from, 4, 5, 1, 2)
    pricing.register_pricing([replacement])
    assert pricing.resolve_price("custom", "model", now) is replacement
    assert pricing.resolve_price("custom", "model", future.effective_from) is future
    assert pricing.resolve_price("custom", "model", initial.effective_from - timedelta(seconds=1)) is None
    assert (
        pricing.price_call(
            dict(
                provider="custom",
                model="model",
                created_at=now,
                input_tokens=10,
                output_tokens=20,
                cached_tokens=30,
                cache_write_tokens=40,
            )
        )[0]
        == 0.00025
    )
    # Public registry mutation and equal-version ties retain the first registered object.
    pricing.MODEL_PRICING.append(pricing.ModelPrice("custom", "model", initial.effective_from, 99, 99))
    assert pricing.resolve_price("custom", "model", now) is replacement
    for provider, model in [("custom", "model"), ("custom", "custom/model"), (None, "custom/model"), (None, "nothing")]:
        with pytest.raises(TypeError):
            pricing.resolve_price(provider, model, now.replace(tzinfo=None))


def test_scan_uses_runtime_pricing(db, tenant, monkeypatch):
    from test_cost_is_one_rule import _call, _write

    price = pricing.ModelPrice("openai", "gpt-4o-mini", datetime(2026, 1, 1, tzinfo=timezone.utc), 10, 20)
    monkeypatch.setattr(pricing, "MODEL_PRICING", [price])
    _write(db, tenant, "custom", [_call()])
    result = scan(db, tenant)
    assert result.totals["cost_usd"] == pytest.approx(pricing.price_call(_call())[0])


def test_cancellation_during_a_page_discards_partial_conversation(db, tenant, monkeypatch):
    from test_cost_is_one_rule import NOW, _turn, _write

    _write(db, tenant, "long", [])
    with db.write_sync() as txn:
        for index in range(20):
            txn.put(TURNS, (tenant, "long", index, 0), _turn(created_at=NOW))
    stopped = threading.Event()
    reads = []
    original = ReadView.range

    def page(view, table, **kwargs):
        reads.append(table)
        rows = original(view, table, **kwargs)
        if table == TURNS:
            stopped.set()
        return rows

    monkeypatch.setattr(ReadView, "range", page)
    result = scan(db, tenant, cancelled=stopped.is_set)
    assert result.stats.stop_reason == "cancelled"
    assert not result.stats.summary_complete
    assert result.conversations == []
    assert reads == [CONVERSATIONS, TURNS]


def test_storage_and_cancellation_callback_errors_propagate(db, tenant, monkeypatch):
    class ReaderFailure(Exception):
        pass

    def fail(*args, **kwargs):
        raise ReaderFailure("read interrupted")

    with pytest.raises(ReaderFailure, match="read interrupted"):
        scan(db, tenant, cancelled=fail)
    monkeypatch.setattr(ReadView, "range", fail)
    with pytest.raises(ReaderFailure, match="read interrupted"):
        scan(db, tenant)


def test_opaque_metadata_and_custom_event_payloads_do_not_enter_calculations(db, tenant):
    from rb2.history.tables import AGUI_EVENTS
    from test_cost_is_one_rule import NOW, _call, _write

    _write(db, tenant, "opaque", [_call(metadata={"annotations": {"irrelevant": {"main": b"opaque"}}})])
    with db.write_sync() as txn:
        conversation = txn.get(CONVERSATIONS, (tenant, "opaque"))
        conversation["metadata"] = {
            "binary": b"private bytes",
            "not_a_json_number": float("nan"),
            "annotations": {"topic": {"main": "billing", "seen": ["billing"], "binary": b"ignored"}},
        }
        txn.put(CONVERSATIONS, (tenant, "opaque"), conversation)
        txn.put(
            AGUI_EVENTS,
            (tenant, "opaque", 0),
            {
                "turn_index": 0,
                "created_at": NOW,
                "event_type": "CUSTOM",
                "event": {"name": "custom.opaque", "value": {"bytes": b"opaque", "number": float("nan")}},
            },
        )
    result = scan(db, tenant)
    assert result.stats.summary_complete
    assert result.conversations[0].main_labels == {"topic": "billing"}
    assert result.turns[0].messages == 0
    assert (
        pricing.price_call({**_call(), "metadata": b"opaque", "event": b"opaque", "raw": float("nan")})[0]
        == result.totals["cost_usd"]
    )


def test_public_facts_and_pulse_preserve_timestamp_offsets_and_precision():
    from rb2.analytics.conversations import conversation_fact
    from rb2.analytics.scan import ScanResult
    from rb2.analytics.turns import turn_facts

    at = datetime(2026, 8, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    started = at + timedelta(microseconds=500001)
    turns, _, _ = turn_facts(
        tenant_id="t",
        conversation_id="c",
        agent="a",
        turn_rows=[(("t", "c", 0, 0), {"created_at": started})],
        call_rows=[],
        event_rows=[],
    )
    conversation = conversation_fact(
        tenant_id="t", conversation_id="c", conversation={"sdk": "a", "created_at": at}, turns=turns
    )
    assert conversation.duration_seconds == 1
    assert conversation.as_row()["created_at"] == at.isoformat()
    assert turns[0].as_row()["created_at"] == started.isoformat()
    pulse = pulse_payload(ScanResult(turns=turns), now=at + timedelta(minutes=1))
    assert pulse["generated_at"] == (at + timedelta(minutes=1)).isoformat()
    assert pulse["recent"][0]["at"] == started.isoformat()


def test_valid_looking_string_is_still_an_undated_python_call():
    from test_cost_is_one_rule import NOW, _call

    assert pricing.call_row_cost_usd(_call(created_at=NOW.isoformat())) is None


def test_public_empty_annotations_need_no_timestamp():
    from rb2.analytics.facts import facts_for_conversation

    assert (
        list(
            facts_for_conversation(
                tenant_id="t", conversation_id="c", conversation={}, turn_time=lambda _: None, conv_turns=0
            )
        )
        == []
    )


def test_renderer_values_are_ignored_by_public_labels_and_scan(db, tenant):
    from rb2.analytics.facts import facts_for_conversation, labels_with_roles
    from test_cost_is_one_rule import _write

    record = {
        "main": {"opaque": b"x"},
        "additional": [b"ignored", "billing", "billing", {"opaque": b"x"}],
        "seen": ["billing", b"ignored", {"opaque": b"x"}, "old", "old"],
        "version": b"v1",
        "turn_index": {"opaque": b"x"},
        "renderer": object(),
    }
    assert labels_with_roles(record) == [("billing", "additional"), ("old", "seen_only")]
    # An entirely opaque label record is empty, not a serialization failure.
    assert labels_with_roles({"main": object(), "additional": [object()], "seen": [object()]}) == []
    _write(db, tenant, "renderer", [])
    with db.write_sync() as txn:
        conversation = txn.get(CONVERSATIONS, (tenant, "renderer"))
        conversation["metadata"] = {"annotations": {"topic": {k: v for k, v in record.items() if k != "renderer"}}}
        txn.put(CONVERSATIONS, (tenant, "renderer"), conversation)
    public = list(
        facts_for_conversation(
            tenant_id=tenant,
            conversation_id="renderer",
            conversation=conversation,
            turn_time=lambda _: conversation["created_at"],
            conv_turns=1,
        )
    )
    result = scan(db, tenant)
    assert result.stats.summary_complete
    assert result.annotations == public
    assert [(fact.label, fact.role) for fact in public] == [("billing", "additional"), ("old", "seen_only")]
    assert all(fact.dim_seen_count == 5 and fact.dim_label_count == 1 for fact in public)
    assert all(fact.version == "b'v1'" and fact.turn_index == 0 for fact in public)
    assert [fact.time_exact for fact in public] == [True, False]


@pytest.mark.parametrize("offset", [None, timezone(timedelta(hours=2))])
def test_public_fact_dates_use_utc_for_naive_inputs_and_retain_aware_offsets(offset):
    from dataclasses import replace

    from rb2.analytics.conversations import conversation_fact
    from rb2.analytics.facts import facts_for_conversation
    from rb2.analytics.turns import turn_facts
    from test_cost_is_one_rule import _call

    at = datetime(2026, 8, 1, 12, 0, 0, 123456, tzinfo=offset)
    started = at + timedelta(seconds=2)
    expected = started.replace(tzinfo=offset or timezone.utc)
    conversation = {
        "created_at": at,
        "metadata": {
            "annotations": {
                "topic": {
                    "main": "billing",
                    "seen": ["billing", "old"],
                    "turn_index": 0,
                }
            }
        },
    }
    annotations = list(
        facts_for_conversation(
            tenant_id="t",
            conversation_id="c",
            conversation=conversation,
            turn_time=lambda _: started,
            conv_turns=1,
        )
    )
    assert [fact.at.isoformat() for fact in annotations] == [expected.isoformat()] * 2
    assert [fact.time_exact for fact in annotations] == [True, False]
    assert all(fact.conv_created_at == at.replace(tzinfo=offset or timezone.utc) for fact in annotations)
    turns, _, _ = turn_facts(
        tenant_id="t",
        conversation_id="c",
        agent="a",
        turn_rows=[(("t", "c", 0, 0), {"created_at": started})],
        call_rows=[],
        event_rows=[],
    )
    # Exercise caller-built TurnFact dates, not only already-normalized turn_facts output.
    fact = conversation_fact(
        tenant_id="t",
        conversation_id="c",
        conversation=conversation,
        turns=[replace(turns[0], created_at=started)],
    )
    assert fact.last_activity_at.isoformat() == expected.isoformat()
    assert fact.created_at.isoformat() == at.replace(tzinfo=offset or timezone.utc).isoformat()
    assert fact.duration_seconds == 2
    # Date normalization for fact calculations must not make undated spend priceable.
    cost = pricing.price_call(_call(created_at=started))[0]
    if offset is None:
        assert cost is None
    else:
        assert cost is not None
