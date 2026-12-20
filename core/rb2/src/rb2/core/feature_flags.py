"""Runtime feature flags: an extension the application put behind a flag, switched on or
off from the launcher console without a restart.

The application decides *which* extensions may be switched — ``rb2.behind_feature_flag(ext,
default=...)`` in its ``configure`` list — and the default each starts from. The operator decides
the current answer. That answer is one row per extension in the host's own ``host/feature_flags``
table (core never reads an extension's tables): ``{enabled, updated_at, updated_by}``, and an absent
row means the declared default.

Every chokepoint asks on the request path, so reads must be cheap: :class:`FeatureFlags` keeps the
whole table as one in-process snapshot, re-read when it is older than :data:`FEATURE_FLAG_TTL_S`,
and invalidated at once by a local write. A switch made on another instance sharing the database is
seen here within that TTL; one made through this instance is seen immediately.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from rb2.db import Database, ReadView, WriteView
from rb2.history.host_schema import FEATURE_FLAGS, HOST

if TYPE_CHECKING:
    from .extension import Extension

#: How stale the in-process snapshot may grow before the next read re-reads the table. A few
#: seconds: a switch is an operator's deliberate act, and a turn should not pay a database round
#: trip to learn that nothing changed.
FEATURE_FLAG_TTL_S = 5.0


#: The parts an extension behind a feature flag may not contribute. The three security slots have
#: exactly one contributor each and answer for every route and turn — switching one off would not
#: remove a feature, it would change who is let in. A channel is the surface a turn arrives
#: through; switching it is unmounting a transport, which the flag does not do.
UNFLAGGABLE_PARTS = ("identity", "access", "scope_source", "channel")


def feature_payload(extension: Extension) -> dict:
    """Keep the public JSON value isolated from the extension that supplied it."""
    payload = extension.config() if extension.config else {}
    if not isinstance(payload, dict):
        raise TypeError(f"extension {extension.id!r} config() must return a JSON object")
    if "enabled" in payload and not isinstance(payload["enabled"], bool):
        raise TypeError(f"extension {extension.id!r} config 'enabled' must be a boolean")
    if payload.get("enabled") is False:
        # A policy's turn hooks must agree with the policy that still governs every route.
        for part in UNFLAGGABLE_PARTS:
            if getattr(extension, part) is not None:
                raise ValueError(f"extension {extension.id!r} contributes {part} and cannot set enabled=False")
    try:
        # Encode as UTF-8 here as well. Escaped lone surrogates survive a JSON
        # round trip but fail when a channel writes the response to the wire.
        return json.loads(json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"extension {extension.id!r} config() must return a JSON object: {exc}") from exc


class UnknownFeatureFlag(KeyError):
    """The extension id is not one this application put behind a feature flag."""


def refuse_unflaggable(extension: Extension) -> None:
    """Refuse, naming the part, an extension that may not be put behind a feature flag."""
    parts = [part for part in UNFLAGGABLE_PARTS if getattr(extension, part) is not None]
    if parts:
        listed = ", ".join(parts)
        raise ValueError(
            f"extension {extension.id!r} contributes {listed}, which cannot be put behind a feature "
            "flag: a security slot or a channel is part of how every request is served. Configure "
            "it with use(), or turn it off with disabled()."
        )


@dataclass(frozen=True)
class FeatureFlagState:
    """One flagged extension as the console shows it: the current answer and where it came from."""

    id: str
    enabled: bool
    default: bool
    updated_at: datetime | None = None
    updated_by: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "enabled": self.enabled,
            "default": self.default,
            "updated_at": self.updated_at.isoformat() if self.updated_at is not None else None,
            "updated_by": self.updated_by,
        }


class _Snapshot:
    """One generation of the cache. In-flight reads may finish only into their own generation."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.lock = asyncio.Lock()
        self.rows: dict[str, dict] = {}
        self.loaded_at: float | None = None


class FeatureFlags:
    """The flagged extensions of one application and their current answers.

    ``defaults`` is ``{extension id: default}`` for every flagged extension; an id outside it is not
    flagged and always answers on. With no flagged extension nothing is ever read.
    """

    def __init__(
        self,
        defaults: Mapping[str, bool] | None = None,
        *,
        ttl_s: float = FEATURE_FLAG_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.defaults: dict[str, bool] = dict(sorted((defaults or {}).items()))
        self._ttl_s = ttl_s
        self._clock = clock
        for name, value in self.defaults.items():
            if not isinstance(value, bool):
                raise TypeError(f"feature flag {name!r} default must be a boolean")
        self._snapshot: _Snapshot | None = None

    @property
    def flagged(self) -> frozenset[str]:
        return frozenset(self.defaults)

    def invalidate(self) -> None:
        """Forget the current database's snapshot before refreshing or detaching it."""
        self._snapshot = None

    async def enabled(self, db: Database | None) -> dict[str, bool]:
        """``{extension id: on?}`` for every flagged extension, from a snapshot at most a TTL old.

        ``db`` is ``None`` before the runtime opens; the declared defaults answer then.
        """
        if not self.defaults:
            return {}
        if db is None:
            return self.defaults.copy()
        rows = await self._refresh(db)
        return {
            name: bool(rows[name]["enabled"]) if name in rows else default for name, default in self.defaults.items()
        }

    async def is_enabled(self, db: Database | None, extension_id: str) -> bool:
        if extension_id not in self.defaults:
            return True
        return (await self.enabled(db))[extension_id]

    async def states(self, db: Database) -> list[FeatureFlagState]:
        """Every flagged extension with its current answer, read fresh — the console's listing."""
        if not self.defaults:
            return []
        rows = await self._refresh(db, fresh=True)
        return [self._state(ext_id, rows.get(ext_id, {})) for ext_id in self.defaults]

    async def set(self, db: Database, extension_id: str, enabled: bool, *, by: str | None) -> FeatureFlagState:
        """Record the operator's answer for one flagged extension and apply it here at once."""
        if extension_id not in self.defaults:
            raise UnknownFeatureFlag(extension_id)
        if not isinstance(enabled, bool):
            raise TypeError(f"feature flag {extension_id!r} enabled must be a boolean")
        row = {"enabled": enabled, "updated_at": datetime.now(timezone.utc), "updated_by": by}

        def write(txn: WriteView) -> None:
            txn.put(FEATURE_FLAGS, (extension_id,), row)

        try:
            await db.awrite(write, HOST.module_id, replicate=False)
        finally:
            # Even a cancelled write may have committed. The next reader must see
            # the database's answer, regardless of which worker completed last.
            self.invalidate()
        return self._state(extension_id, row)

    async def _refresh(self, db: Database, *, fresh: bool = False) -> dict[str, dict]:
        def read(view: ReadView) -> dict[str, dict]:
            return {key[0]: value for key, value in view.prefix(FEATURE_FLAGS)}

        if self._snapshot is None or self._snapshot.db is not db:
            self._snapshot = _Snapshot(db)
        snapshot = self._snapshot
        async with snapshot.lock:
            now = self._clock()
            if fresh or snapshot.loaded_at is None or now - snapshot.loaded_at >= self._ttl_s:
                snapshot.rows = await db.aread(read)
                snapshot.loaded_at = now
            return snapshot.rows

    def _state(self, extension_id: str, row: dict) -> FeatureFlagState:
        return FeatureFlagState(
            id=extension_id,
            enabled=bool(row.get("enabled", self.defaults[extension_id])),
            default=self.defaults[extension_id],
            updated_at=row.get("updated_at"),
            updated_by=row.get("updated_by"),
        )
