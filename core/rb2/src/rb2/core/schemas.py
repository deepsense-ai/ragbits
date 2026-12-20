"""Channel-neutral schema collection: core tables plus each resolved extension's declaration.

The serving configuration supplies its resolved extension set. Offline commands can discover
installed factories, preserving the historical backfill/owner-restamp behavior without importing
HTTP orchestration into storage. Configured application-only schemas still need the same explicit
extension set; discovery cannot reconstruct arbitrary application configuration.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextvars import copy_context
from typing import Any, TypeVar

from rb2.core.extension import discover_extensions, extension_distribution
from rb2.db import Schema
from rb2.history.host_schema import HOST, HOST_OWNER, HOST_SCHEMA
from rb2.history.tables import CORE_SCHEMA

#: The owner of an extension's module id when no installed distribution declares its entry point
#: — a ``use()``-only object or a test double. Stable across boots, and distinct from any real
#: distribution name, so a later install under the same id is the changed owner it should be.
UNPACKAGED_OWNER = "<unpackaged>"


def installed_schemas(extensions: Mapping[str, Any] | None = None) -> dict[str, Schema]:
    """Every module's schema exactly as the serving app applies them at boot: ``core`` and each
    installed extension that declares one — ``auth`` among them, discovered rather than named.
    ``extensions`` defaults to entry-point discovery, so the CLI sees the same modules the server
    it migrates did."""
    # The host's own tables (runs, commits, revocations, assigned revisions, the canary
    # salt) are additive and ride the same boot step, so a legacy instance and a host open the
    # same table set and a file moved between them needs no migration.
    schemas: dict[str, Schema] = {"core": CORE_SCHEMA, HOST.module_id: HOST_SCHEMA}
    for ext in (extensions if extensions is not None else discover_extensions()).values():
        if (schema := getattr(ext, "schema", None)) is not None:
            schemas[ext.id] = schema
    return schemas


def schema_owners(extensions: Mapping[str, Any] | None = None) -> dict[str, str]:
    """The distribution owning each module id of :func:`installed_schemas` — what
    ``apply_schemas`` stamps next to the format version and refuses a change of.
    ``core`` is the ``rb2`` wheel's; every other module id, ``auth`` included, is owned by the
    distribution declaring its entry point. ``auth`` was hardcoded here alongside ``core`` while it
    was in-wheel-adjacent; discovery answers ``rb2-auth`` for it now, which is the same string,
    so no stamped database sees its owner change."""
    # `core` stays named: it is the ragbits wheel's own module and declares no entry point.
    owners = {"core": "ragbits", HOST.module_id: HOST_OWNER}
    for ext in (extensions if extensions is not None else discover_extensions()).values():
        if getattr(ext, "schema", None) is not None:
            owners[ext.id] = extension_distribution(ext.id) or UNPACKAGED_OWNER
    return owners


_T = TypeVar("_T")


async def run_schema_worker(apply: Callable[..., _T], *args: Any) -> _T:
    """Join schema application before the host releases the database, even on repeated cancellation."""
    # asyncio.run cancels every Task on shutdown, including a shielded
    # to_thread Task. An executor Future still tracks the worker to completion.
    task = asyncio.get_running_loop().run_in_executor(None, copy_context().run, apply, *args)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                continue
        if not task.cancelled():
            # Retrieve a late failure without replacing the caller's cancellation.
            task.exception()
        raise
