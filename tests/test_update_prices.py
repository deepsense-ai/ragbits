"""The pricing seed's conversion rules (``bin/update_prices.py``, ADR 0123)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("update_prices", ROOT / "bin" / "update_prices.py")
assert _spec is not None and _spec.loader is not None
update_prices = importlib.util.module_from_spec(_spec)
sys.modules["update_prices"] = update_prices  # dataclasses resolve postponed annotations by module name
_spec.loader.exec_module(update_prices)

JAN = datetime(2026, 1, 1, tzinfo=timezone.utc)
SEP = datetime(2026, 9, 14, tzinfo=timezone.utc)


def _entry(**overrides: object) -> dict:
    entry: dict = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 1.5e-07,
        "output_cost_per_token": 6e-07,
    }
    entry.update(overrides)
    return entry


def _snapshot(entries: dict[str, dict]) -> dict[tuple[str, str], object]:
    return update_prices.Snapshot(entries).rates


@pytest.mark.parametrize(
    "overrides",
    [
        {"input_cost_per_token": 0.135, "output_cost_per_token": 0.54},
        {"input_cost_per_token": 0, "output_cost_per_token": 1.8e-06},
        {"input_cost_per_token": 0, "output_cost_per_token": 0},
        {"input_cost_per_token": True},
        {"input_cost_per_token": float("nan")},
        {"input_cost_per_request": 0.005},
        {"input_dbu_cost_per_token": 0.001},
        {"mode": "embedding"},
    ],
)
def test_an_entry_that_cannot_be_billed_per_token_is_not_a_price_row(overrides: dict) -> None:
    assert _snapshot({"m": _entry(**overrides)}) == {}


def test_rates_convert_to_usd_per_million_with_the_legacy_cache_hit_key() -> None:
    rates = _snapshot({"m": _entry(input_cost_per_token_cache_hit=7.5e-08)})[("openai", "m")]
    assert (rates.input, rates.output, rates.cached_input, rates.cache_write) == (0.15, 0.6, 0.075, None)


@pytest.mark.parametrize(
    ("key", "provider", "expected"),
    [
        ("gemini/gemini-2.5-pro", "gemini", ("gemini", "gemini-2.5-pro")),
        (
            "anthropic.claude-haiku-4-5-20251001-v1:0",
            "bedrock_converse",
            ("bedrock", "anthropic.claude-haiku-4-5-20251001-v1:0"),
        ),
        ("vertex_ai/claude-sonnet-4-5", "vertex_ai-anthropic_models", ("vertex_ai", "claude-sonnet-4-5")),
        ("command-r", "cohere_chat", ("cohere", "command-r")),
        ("openrouter/openai/gpt-4o", "openrouter", ("openrouter", "openai/gpt-4o")),
    ],
)
def test_a_row_is_keyed_by_routing_provider_and_bare_model(key: str, provider: str, expected: tuple[str, str]) -> None:
    assert list(_snapshot({key: _entry(litellm_provider=provider)})) == [expected]


def test_a_changed_rate_becomes_a_new_version_and_an_unchanged_one_keeps_its_date() -> None:
    existing = [update_prices.Rates(0.15, 0.6, None, None).row("openai", "same", JAN)]
    existing += [update_prices.Rates(1.0, 2.0, None, None).row("openai", "moved", JAN)]
    snapshot = update_prices.Snapshot({"same": _entry(), "moved": _entry(input_cost_per_token=2e-06)})

    rows = update_prices.merge(existing, snapshot, SEP)

    assert [(r["model"], r["effective_from"][:10], r["input_usd_per_mtok"]) for r in rows] == [
        ("moved", "2026-01-01", 1.0),
        ("moved", "2026-09-14", 2.0),
        ("same", "2026-01-01", 0.15),
    ]


def test_a_same_dated_rerun_replaces_the_version_rather_than_duplicating_it() -> None:
    existing = [update_prices.Rates(1.0, 2.0, None, None).row("openai", "m", JAN)]
    snapshot = update_prices.Snapshot({"m": _entry(input_cost_per_token=2e-06)})

    rows = update_prices.merge(existing, snapshot, JAN)

    assert [(r["effective_from"][:10], r["input_usd_per_mtok"]) for r in rows] == [("2026-01-01", 2.0)]


def test_a_snapshot_older_than_the_newest_version_is_refused() -> None:
    existing = [update_prices.Rates(1.0, 2.0, None, None).row("openai", "m", SEP)]
    snapshot = update_prices.Snapshot({"m": _entry(input_cost_per_token=2e-06)})

    with pytest.raises(update_prices.BackdatedSnapshot, match="openai/m"):
        update_prices.merge(existing, snapshot, JAN)


def test_the_rendered_seed_is_strict_json_one_row_per_line() -> None:
    rows = [update_prices.Rates(0.15, 0.6, None, None).row("openai", "m", JAN)]
    text = update_prices.render(rows)
    assert json.loads(text) == rows
    assert text.count("\n") == len(rows) + 2
