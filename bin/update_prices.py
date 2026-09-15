#!/usr/bin/env python3
"""Refresh the embedded pricing seed from LiteLLM's model price map (ADR 0123).

`core/rb2-db/analytics/prices.json` is the one price table every reader shares (ADR 0077). It was
hand-kept, four rows, and so knew nothing about the models an application actually runs. LiteLLM
maintains the list that framework already prices calls with — thousands of models with the same
input / output / cache-read / cache-write rates `ModelPrice` carries — so the seed is a snapshot of
that file, converted, and this script is the conversion.

Run by hand, never in CI: a price change is a reviewed diff, not a build side effect.

    uv run python bin/update_prices.py --effective-from 2026-09-14

**Versioning rule.** Prices are versioned by `effective_from` and a stored call is priced by the
version in force at its instant, so this script *merges* rather than overwrites: a model whose
newest row already has these rates keeps that row and its date; a model whose rates changed gets a
new row dated `--effective-from`, or has its row replaced when that is the date it already carries;
a model the snapshot no longer lists keeps its history. A date older than a model's newest version
is refused outright — history is never back-dated. The first snapshot was taken with
`--effective-from 2026-01-01`, the date the hand-kept rows carried, so nothing priced against them
moved.

**What is a price row.** A LiteLLM entry in `chat` or `responses` mode billed per token on both
axes, at a rate that is finite, above zero and below `MAX_USD_PER_MTOK`. A zero on either axis is
not a free axis but a billing basis the readers cannot carry (per request, per DBU), and a rate in
the thousands of dollars per million tokens is an upstream typo (the dearest genuine model is
hundreds) — either would print a confident, wrong spend, the "silently zero" the readers refuse,
so both are rejected and named on stderr. Tiered, batch, priority and audio rates are ignored:
the readers bill four token kinds and nothing else.

**Keys.** A row is keyed by the provider a caller routes through and the bare model name. LiteLLM
names the provider in `litellm_provider` — sometimes as an API family (`bedrock_converse`,
`vertex_ai-anthropic_models`, `cohere_chat`) that no caller ever writes — and often repeats the
routing prefix in the key (`gemini/gemini-2.5-pro`). `PROVIDER_ALIASES` folds the families onto
their routing prefix; a leading `"{provider}/"` comes off the model; a prefix that is *not* the
provider (`openrouter/openai/gpt-4o` → model `openai/gpt-4o`) is part of the model name and stays.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "core/rb2-db/analytics/prices.json"
MODES = {"chat", "responses"}
PER_MTOK = 1_000_000
#: The dearest genuine rate in the map is in the hundreds; a rate past this is a per-thousand or
#: per-million figure filed in a per-token field.
MAX_USD_PER_MTOK = 1_000.0
#: A LiteLLM API family → the routing prefix a caller writes; every other provider is its own name.
PROVIDER_ALIASES = {"bedrock_converse": "bedrock", "cohere_chat": "cohere"}
#: Billing bases the readers cannot carry: an entry priced this way is not a per-token row even
#: when it also lists a per-token rate for the other axis.
OTHER_BASES = ("input_cost_per_request", "_dbu_")


class BackdatedSnapshot(ValueError):
    """`--effective-from` predates a version already on record for a model."""


@dataclass(frozen=True)
class Rates:
    """One version's four rates, USD per million tokens; the two cache rates are optional."""

    input: float
    output: float
    cached_input: float | None
    cache_write: float | None

    @classmethod
    def of(cls, entry: dict) -> Rates | None:
        """The entry's rates, or ``None`` with the reason on stderr when it is not a per-token row."""
        if any(any(base in key for base in OTHER_BASES) for key in entry):
            return None
        input_rate, output_rate = entry.get("input_cost_per_token"), entry.get("output_cost_per_token")
        if not cls._billable(input_rate) or not cls._billable(output_rate):
            return None
        return cls(
            input=cls._per_mtok(input_rate),
            output=cls._per_mtok(output_rate),
            cached_input=cls._optional(
                entry.get("cache_read_input_token_cost", entry.get("input_cost_per_token_cache_hit"))
            ),
            cache_write=cls._optional(entry.get("cache_creation_input_token_cost")),
        )

    @classmethod
    def from_row(cls, row: dict) -> Rates:
        return cls(
            input=row["input_usd_per_mtok"],
            output=row["output_usd_per_mtok"],
            cached_input=row.get("cached_input_usd_per_mtok"),
            cache_write=row.get("cache_write_usd_per_mtok"),
        )

    def row(self, provider: str, model: str, effective_from: datetime) -> dict:
        return {
            "provider": provider,
            "model": model,
            "effective_from": effective_from.isoformat(),
            "input_usd_per_mtok": self.input,
            "output_usd_per_mtok": self.output,
            "cached_input_usd_per_mtok": self.cached_input,
            "cache_write_usd_per_mtok": self.cache_write,
        }

    @staticmethod
    def _billable(per_token: object) -> bool:
        if isinstance(per_token, bool) or not isinstance(per_token, (int, float)) or not math.isfinite(per_token):
            return False
        return 0 < per_token * PER_MTOK <= MAX_USD_PER_MTOK

    @staticmethod
    def _per_mtok(per_token: float) -> float:
        return round(per_token * PER_MTOK, 9)

    @classmethod
    def _optional(cls, per_token: object) -> float | None:
        return cls._per_mtok(per_token) if cls._billable(per_token) else None


def routing_key(key: str, litellm_provider: str) -> tuple[str, str]:
    """``(provider, model)`` as a caller would write them — see the module docstring on keys."""
    provider = PROVIDER_ALIASES.get(litellm_provider, litellm_provider)
    if provider.startswith("vertex_ai-"):
        provider = "vertex_ai"
    model = key.removeprefix(f"{provider}/")
    return provider, model


class Snapshot:
    """The LiteLLM map read into `(provider, model) -> Rates`; rejections and conflicts on stderr."""

    def __init__(self, entries: dict[str, dict]) -> None:
        self.rates: dict[tuple[str, str], Rates] = {}
        for key, entry in entries.items():
            self._take(key, entry)

    def _take(self, key: str, entry: dict) -> None:
        provider = entry.get("litellm_provider")
        if not isinstance(provider, str) or entry.get("mode") not in MODES:
            return
        rates = Rates.of(entry)
        if rates is None:
            print(f"rejected: {key} is not billed per token within bounds", file=sys.stderr)
            return
        pair = routing_key(key, provider)
        known = self.rates.get(pair)
        if known is None or known == rates:
            self.rates[pair] = rates
        else:
            print(f"conflict: {key} ignored, {pair[0]}/{pair[1]} already priced differently", file=sys.stderr)


def merge(existing: list[dict], snapshot: Snapshot, effective_from: datetime) -> list[dict]:
    """The existing seed plus one version per pair whose rates moved or are new — never back-dated."""
    newest: dict[tuple[str, str], dict] = {}
    for row in sorted(existing, key=lambda r: datetime.fromisoformat(r["effective_from"])):
        newest[(row["provider"], row["model"])] = row
    rows = list(existing)
    for pair, rates in snapshot.rates.items():
        current = newest.get(pair)
        if current is not None:
            if Rates.from_row(current) == rates:
                continue
            current_from = datetime.fromisoformat(current["effective_from"])
            if current_from > effective_from:
                raise BackdatedSnapshot(f"{pair[0]}/{pair[1]} already has a version from {current_from.date()}")
            if current_from == effective_from:
                rows.remove(current)
        rows.append(rates.row(pair[0], pair[1], effective_from))
    rows.sort(key=lambda r: (r["provider"], r["model"], r["effective_from"]))
    return rows


def render(rows: list[dict]) -> str:
    """One row per line: a re-snapshot reviews as the rows that changed, not as one blob."""
    return "[\n" + ",\n".join("  " + json.dumps(row, allow_nan=False) for row in rows) + "\n]\n"


def default_source() -> Path:
    """LiteLLM's bundled copy of the map, located without importing the package (its import
    fetches the live map from GitHub, which this script neither needs nor wants)."""
    spec = importlib.util.find_spec("litellm")
    if spec is None or spec.origin is None:
        raise SystemExit("litellm is not installed here; pass --source PATH to its price map")
    return Path(spec.origin).parent / "model_prices_and_context_window_backup.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, default=None, help="LiteLLM price map (default: the installed copy)")
    parser.add_argument(
        "--effective-from", type=date.fromisoformat, required=True, help="date changed rates take effect"
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    source = args.source or default_source()
    entries = json.loads(source.read_text())
    entries.pop("sample_spec", None)
    snapshot = Snapshot(entries)
    existing = json.loads(args.out.read_text()) if args.out.exists() else []
    effective_from = datetime.combine(args.effective_from, datetime.min.time(), tzinfo=timezone.utc)
    try:
        rows = merge(existing, snapshot, effective_from)
    except BackdatedSnapshot as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return 1
    args.out.write_text(render(rows))
    print(
        f"{len(snapshot.rates)} priced models in {source.name}; "
        f"{len(rows)} rows in {args.out} ({len(rows) - len(existing)} new)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
