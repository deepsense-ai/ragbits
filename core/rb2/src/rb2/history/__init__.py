"""ragbits history PoC — provider-native conversation history persistence.

Design under test (see README in this package):

* Every agent SDK — OpenAI Agents SDK, Claude Agent SDK, Pydantic AI — persists its
  native message format LOSSLESSLY into one shared hybrid ``messages`` table (common
  typed columns + ``native`` JSONB source of truth + SDK-specific ``extras`` JSONB),
  normalised at write time by a small per-SDK codec. One ``turns`` table holds per-run
  usage (failed runs included) and ``llm_calls`` the per-model-call grain. We assume
  one SDK per project; adding an SDK is a Python-only change (codec, no schema change).
* ``aggregate`` is the stable read API for metrics (token usage + USD cost), computed
  as Python rollups over the core tables (the old SQL views).
* Multimodal content is stored out-of-band in the blob store (the embedded ``core/blobs``
  table, keyed by tenant + sha256) and referenced from the log by a content-addressed
  ``blob://`` URI; no object-store backend is built.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "2.0.0rc2"
