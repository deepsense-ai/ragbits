"""The Insights contract fixtures (``contract/insights/v1``) as datasets tests can serve (ADR 0287).

Feature work develops against these before the real providers land: ``fixture_dataset(id)`` is the
contract's dataset answered from the normative rows, honouring the query's filters and limit and
reporting the fixture's population metrics.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rb2.analytics import DatasetResult, DefaultPanel
from rb2.analytics.insights import CONTRACTS, build

ROOT = Path(__file__).resolve().parent.parent / "contract" / "insights" / "v1"


def load(name: str) -> Any:
    """One fixture document, by its path under ``contract/insights/v1`` (``"rating.json"``)."""
    return json.loads((ROOT / name).read_text())


def dataset_fixture(dataset_id: str) -> dict[str, Any]:
    return load(f"datasets/{dataset_id}.json")


def fixture_dataset(dataset_id: str):
    """The contract dataset ``dataset_id`` served from its fixture rows."""
    contract = CONTRACTS[dataset_id]
    fixture = dataset_fixture(dataset_id)

    def provider(query, context):
        rows = [row for row in fixture["result"]["rows"] if query.matches(row)]
        return DatasetResult(
            rows=rows[: query.limit],
            truncated=len(rows) > query.limit,
            total_rows=len(rows),
            metrics=fixture["result"]["metrics"],
        )

    panels = [DefaultPanel(id=panel, title=panel) for panel in contract.panels]
    return build(contract, provider, title=f"{dataset_id} (fixture)", panels=panels)


def fixture_datasets() -> list:
    return [fixture_dataset(dataset_id) for dataset_id in CONTRACTS]
