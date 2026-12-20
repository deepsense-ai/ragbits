"""Runtime feature flags: an extension the application put behind a flag, switched on or
off from the launcher console without a restart.

The application decides *which* extensions may be switched — ``rb2.behind_feature_flag(ext,
default=...)`` in its ``configure`` list — and the default each starts from. The operator decides
the current answer. That answer is one row per extension in the host's own ``host/feature_flags``
table (core never reads an extension's tables): ``{enabled, updated_at, updated_by}``, and an absent
row means the declared default.

Every chokepoint asks on the request path, so reads must be cheap: :class:`FeatureFlags` keeps the
whole table as one in-process snapshot, re-read when it is older than :data:`FEATURE_FLAG_TTL_S`,
and replaced at once by a local write. A switch made on another instance sharing the database is
seen here within that TTL; one made through this instance is seen immediately.
"""

from __future__ import annotations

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
        return json.loads(json.dumps(payload, allow_nan=False))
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
        self._rows: dict[str, dict] = {}
        self._loaded_at: float | None = None

    @property
    def flagged(self) -> frozenset[str]:
        return frozenset(self.defaults)

    def invalidate(self) -> None:
        """Forget the current database's snapshot before refreshing or detaching it."""
        self._rows = {}
        self._loaded_at = None

    async def enabled(self, db: Database | None) -> dict[str, bool]:
        """``{extension id: on?}`` for every flagged extension, from a snapshot at most a TTL old.

        ``db`` is ``None`` before the runtime opens; the declared defaults answer then.
        """
        if not self.defaults:
            return {}
        if db is None:
            return self.defaults.copy()
        await self._refresh(db)
        return {ext_id: self._enabled(ext_id) for ext_id in self.defaults}

    async def is_enabled(self, db: Database | None, extension_id: str) -> bool:
        if extension_id not in self.defaults:
            return True
        return (await self.enabled(db))[extension_id]

    async def states(self, db: Database) -> list[FeatureFlagState]:
        """Every flagged extension with its current answer, read fresh — the console's listing."""
        self.invalidate()
        await self._refresh(db)
        return [self._state(ext_id) for ext_id in self.defaults]

    async def set(self, db: Database, extension_id: str, enabled: bool, *, by: str | None) -> FeatureFlagState:
        """Record the operator's answer for one flagged extension and apply it here at once."""
        if extension_id not in self.defaults:
            raise UnknownFeatureFlag(extension_id)
        row = {"enabled": bool(enabled), "updated_at": datetime.now(timezone.utc), "updated_by": by}

        def write(txn: WriteView) -> None:
            txn.put(FEATURE_FLAGS, (extension_id,), row)

        await db.awrite(write, HOST.module_id, replicate=False)
        self._rows[extension_id] = row
        return self._state(extension_id)

    async def _refresh(self, db: Database) -> None:
        now = self._clock()
        if self._loaded_at is not None and now - self._loaded_at < self._ttl_s:
            return

        def read(view: ReadView) -> dict[str, dict]:
            return {key[0]: value for key, value in view.prefix(FEATURE_FLAGS)}

        self._rows = await db.aread(read)
        self._loaded_at = now

    def _enabled(self, extension_id: str) -> bool:
        row = self._rows.get(extension_id)
        return self.defaults[extension_id] if row is None else bool(row["enabled"])

    def _state(self, extension_id: str) -> FeatureFlagState:
        row = self._rows.get(extension_id) or {}
        return FeatureFlagState(
            id=extension_id,
            enabled=self._enabled(extension_id),
            default=self.defaults[extension_id],
            updated_at=row.get("updated_at"),
            updated_by=row.get("updated_by"),
        )
