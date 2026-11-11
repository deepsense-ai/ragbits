"""Provided datasets: another extension's datasets, discovered by entry point (ADR 0270).

An application hands its own datasets to the factory (``analytics(datasets=[...])``). An *extension*
that keeps operational data worth pivoting — experiment assignments, evaluation scores — instead
declares its **provided datasets** in the ``rb2.analytics.datasets`` group, named by its own
extension id::

    [project.entry-points."rb2.analytics.datasets"]
    experiments = "rb2.experiments.analytics:datasets"

The value is a zero-argument callable returning a sequence of :class:`~.datasets.Dataset`. Three
rules keep it a provider of *this* extension and nothing more:

- every dataset id is namespaced by the provider's name (``experiments.assignments``), so two
  providers never collide and an application's ``shop.orders`` is never shadowed;
- a provider whose extension is not enabled on the server — not installed, disabled by the
  application, or switched off by a feature flag — contributes nothing to discovery or reads, checked
  on every request against the runtime, so flipping the flag needs no restart;
- a provider that fails to load or declares an invalid dataset is logged and left out: a broken
  extension never takes the Analytics page down with it.
"""

from __future__ import annotations

import importlib.metadata
import logging
import re
from collections.abc import Mapping, Sequence

from .datasets import Dataset, DatasetDefinitionError, validate_datasets

logger = logging.getLogger("serve")

#: The entry-point group provided datasets are declared in, named ``rb2.<extension id>.<kind>``.
DATASET_PROVIDER_GROUP = "rb2.analytics.datasets"

_OWNER = re.compile(r"[a-z][a-z0-9_]*\Z")


def provided_datasets(owner: str, datasets: Sequence[Dataset]) -> tuple[Dataset, ...]:
    """Check one provider's answer: valid datasets, each namespaced by ``owner``."""
    if not _OWNER.match(owner):
        raise DatasetDefinitionError(f"datasets provider name {owner!r} is not an extension id")
    checked = validate_datasets(datasets)
    for dataset in checked:
        if not dataset.id.startswith(f"{owner}."):
            raise DatasetDefinitionError(
                f"dataset {dataset.id!r} from provider {owner!r} must be named {owner}.<table>"
            )
    return checked


def discover_dataset_providers() -> dict[str, tuple[Dataset, ...]]:
    """Every installed provider's datasets, by provider (extension) id."""
    found: dict[str, tuple[Dataset, ...]] = {}
    for ep in sorted(importlib.metadata.entry_points(group=DATASET_PROVIDER_GROUP), key=lambda e: e.name):
        try:
            found[ep.name] = provided_datasets(ep.name, ep.load()())
        except Exception:  # noqa: BLE001 — one broken provider is left out, with its cause logged
            logger.exception("analytics datasets provided by %s failed to load — left out", ep.name)
    return found


def owners_of(providers: Mapping[str, Sequence[Dataset]]) -> dict[str, str]:
    """``{dataset id: provider id}`` for the discovered datasets."""
    return {dataset.id: owner for owner, datasets in providers.items() for dataset in datasets}
