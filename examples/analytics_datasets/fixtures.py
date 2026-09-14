"""Write the wire answers of both example configurations as JSON contract fixtures.

The console's tests load these files and run them through the same parsing, panel building and table
preparation the Analytics page uses — so the claim that one console build renders both applications
is checked against what the library actually serves, not against a hand-written imitation.
``tests/test_analytics_datasets.py`` fails when a fixture no longer matches the library's answer;
regenerate with::

    uv run python examples/analytics_datasets/fixtures.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
#: Small on purpose: both answers come back truncated, which is part of what the console must show.
LIMITS = {"support_desk": 40, "shop_orders": 30}


def build(name: str) -> dict[str, Any]:
    sys.path.insert(0, str(HERE))
    try:
        module = __import__(name)
    finally:
        sys.path.remove(str(HERE))
    from rb2.analytics.dataset_router import QueryBody, run_dataset
    from rb2.analytics.datasets import discovery_payload

    extension = module.build_app()._resolve_extensions()["analytics"]
    datasets = module.SUPPORT if name == "support_desk" else module.ORDERS
    previous = os.environ.get("RAGBITS_LAUNCHER")
    os.environ["RAGBITS_LAUNCHER"] = "1"
    try:
        announced = extension.config()
    finally:
        if previous is None:
            os.environ.pop("RAGBITS_LAUNCHER", None)
        else:
            os.environ["RAGBITS_LAUNCHER"] = previous
    query = asyncio.run(run_dataset(datasets, QueryBody(limit=LIMITS[name]), db=None, operator="ada@example.com"))
    assert isinstance(query, dict), query
    return {
        "features": {"analytics": announced},
        "discovery": discovery_payload([datasets]),
        "queries": {datasets.id: query},
    }


def render(name: str) -> str:
    return json.dumps(build(name), indent=2, sort_keys=True) + "\n"


def main() -> None:
    FIXTURES.mkdir(exist_ok=True)
    for name in LIMITS:
        (FIXTURES / f"{name}.json").write_text(render(name))


if __name__ == "__main__":
    main()
