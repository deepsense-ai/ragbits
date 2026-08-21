"""The replication drain: ships the outbox to the launcher-hosted aggregate (@nb/adr/0035).

The outbox (:mod:`.replication`) is written in the turn's transaction; this module is the
background task that empties it. Its shape is the decision of @nb/adr/0035:

- **The commit triggers a drain, not a clock.** :class:`ReplicationDrain` is nudged from the
  database's commit hook the moment a journalled write lands; one drain runs at a time and turns
  committed meanwhile ride the next one, so bursts coalesce into batches of at most
  :data:`~.replication.DRAIN_BATCH_SIZE` without tuning.
- **A periodic sweep is the retry path** — ``RAGBITS_REPLICATION_DRAIN_INTERVAL_S`` (5 s) — and
  a failed drain backs off from that interval, doubling to :data:`BACKOFF_CEILING_S`. An
  unreachable aggregate never reaches the write path: the outbox grows on disk, a warning is
  logged once its oldest row is older than :data:`STALE_WARNING_S`, and turns are never refused.
- **A planned shutdown drains before it exits** — :meth:`ReplicationDrain.drain_until` under
  ``RAGBITS_REPLICATION_SHUTDOWN_DRAIN_S`` (20 s), called from the app lifespan after in-flight
  turns have been persisted, so only a crash loses what is queued.

Delivery is **at-least-once**: an outbox row is deleted only after the aggregate answered
``applied`` or ``duplicate`` for its turn id, and the aggregate is idempotent on that id
(@nb/adr/0036's ``replicated_turns``). ``stale_lease`` and ``invalid`` are final — the row is
dropped and logged, as @nb/adr/0032 prescribes for a fenced-off append — while ``error`` and
``blobs_missing`` leave the row in place for the next sweep. Blob bytes go ahead of the envelope
that references them (@nb/adr/0036): each ``blob_refs`` entry is read from the local
``core/blobs`` row and ``PUT`` before the batch ships; a ref whose bytes are no longer on disk
(erased since) is dropped from the envelope, because the delete that removed it follows in a
later turn and a ref that can never be uploaded would hold the queue forever.

The envelope the wire carries is the outbox row plus what only the drain knows at ship time:
``instance_id``, ``lease_generation`` — what the conversation lease of @nb/adr/0032 grants this
instance, acquired and renewed at ship time through :class:`~.lease.ConversationLeases` (a
conversation-less envelope carries :data:`~.lease.PRE_LEASE_GENERATION`, @nb/adr/0037) — and
``seq``, the outbox id. A turn whose conversation another instance holds the lease on waits in the
outbox, and everything queued behind it waits with it, until the lease lapses or the contest is
given up (:mod:`.lease`); on shutdown, after the drain, every held lease is released.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

import httpx
from rb2.db import Database, Schema

from .lease import ConversationLeases, NoLeases
from .replication import DRAIN_BATCH_SIZE, acknowledge, depth, pending
from .tables import BLOBS

logger = logging.getLogger(__name__)

#: A failed drain's retry interval doubles up to this (@nb/adr/0035).
BACKOFF_CEILING_S = 60.0
#: Warn once the oldest queued turn is older than this (@nb/adr/0035).
STALE_WARNING_S = 60.0
#: The aggregate routes, relative to the launcher origin the contract hands the instance.
ROUTE_PREFIX = "/ragbits/aggregate"
BLOB_SCHEME = "blob://"


class AggregateUnavailable(RuntimeError):
    """The aggregate could not be reached or answered with a server-side failure; retry later."""


# --------------------------------------------------------------------------------------
# Wire encoding
# --------------------------------------------------------------------------------------


def wire_key(key: tuple | list) -> list:
    """A tuple key in the aggregate's wire form: ``str`` → string, ``int`` → number, ``bytes`` →
    unpadded base64url (what the launcher's ``to_sql`` decodes)."""
    return [
        base64.urlsafe_b64encode(bytes(part)).rstrip(b"=").decode("ascii")
        if isinstance(part, (bytes, bytearray))
        else part
        for part in key
    ]


def wire_json_default(value: Any) -> Any:
    """JSON for a row value: datetimes as ISO-8601, bytes as ``{"$bytes": <base64>}``."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError(f"cannot serialise {type(value).__name__} for the aggregate")


def schema_tables(schemas: Mapping[str, Schema]) -> list[dict]:
    """Every replicating ``TableSpec`` of every module, as ``PUT /schema`` takes them."""
    return [
        {"module": module_id, "table": spec.name, "key": [{"name": c.name, "kind": c.kind} for c in spec.key]}
        for module_id, schema in schemas.items()
        for spec in schema.replicating
    ]


def envelope_for(outbox_id: int, row: dict, *, instance_id: str, lease_generation: int) -> dict:
    """The outbox row as the wire envelope of @nb/adr/0036, stamped with what the drain knows."""
    return {
        "turn_id": row["turn_id"],
        "kind": row.get("kind", "turn"),
        "tenant": row["tenant"] or "",
        "conversation_id": row.get("conversation_id"),
        "instance_id": instance_id,
        "lease_generation": lease_generation,
        "seq": outbox_id,
        "rows": [{"table": r["table"], "key": wire_key(r["key"]), "value": r["value"]} for r in row["rows"]],
        "blob_refs": list(row.get("blob_refs") or []),
    }


# --------------------------------------------------------------------------------------
# The HTTP client — the aggregate API is the contract, never the engine (@nb/adr/0036)
# --------------------------------------------------------------------------------------


class AggregateClient:
    """The instance's side of ``/ragbits/aggregate/*`` under its project-scoped bearer token."""

    def __init__(self, url: str, token: str, *, timeout_s: float = 30.0) -> None:
        self.url = url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=self.url + ROUTE_PREFIX,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(timeout_s, connect=5.0),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, request: Callable[[], Any]) -> httpx.Response:
        try:
            response = await request()
        except httpx.HTTPError as exc:
            raise AggregateUnavailable(f"{self.url}: {exc}") from exc
        if response.status_code >= 500:
            raise AggregateUnavailable(f"{self.url}: {response.status_code} {response.text[:200]}")
        return response

    async def register_schema(self, tables: list[dict]) -> None:
        """``PUT /schema`` — idempotent; a ``409`` means a table's key shape changed under the
        aggregate, which no retry fixes: it is raised as-is so the log names it."""
        response = await self._send(lambda: self._http.put("/schema", json={"tables": tables}))
        if response.status_code != 204:
            raise RuntimeError(f"aggregate refused the schema: {response.status_code} {response.text[:300]}")

    async def put_blob(self, tenant: str, digest: str, media_type: str, data: bytes) -> None:
        """``PUT /blobs/{tenant}/{digest}`` — 204 first time and every time (content-addressed)."""
        response = await self._send(
            lambda: self._http.put(
                f"/blobs/{tenant}/{digest}",
                content=data,
                headers={"Content-Type": media_type or "application/octet-stream"},
            )
        )
        if response.status_code != 204:
            raise RuntimeError(f"aggregate refused blob {digest}: {response.status_code} {response.text[:300]}")

    async def acquire_lease(self, tenant: str, conversation_id: str, instance_id: str, *, ttl_s: int) -> dict:
        """``POST /leases`` — the conditional take-or-renew of @nb/adr/0032. ``200`` is
        ``{granted: true, lease_generation, lease_until}``; ``409`` is ``{granted: false,
        owner_instance, lease_until}``. Both come back as the dict; anything else is the
        launcher's fault and retried."""
        body = {"tenant": tenant, "conversation_id": conversation_id, "instance_id": instance_id, "ttl_s": ttl_s}
        response = await self._send(lambda: self._http.post("/leases", json=body))
        if response.status_code not in (200, 409):
            raise AggregateUnavailable(f"{self.url}: POST /leases → {response.status_code} {response.text[:300]}")
        return response.json()

    async def release_lease(self, tenant: str, conversation_id: str, instance_id: str) -> None:
        """``DELETE /leases`` — always ``204``; a lease the caller does not own is left alone."""
        body = {"tenant": tenant, "conversation_id": conversation_id, "instance_id": instance_id}
        response = await self._send(lambda: self._http.request("DELETE", "/leases", json=body))
        if response.status_code != 204:
            raise AggregateUnavailable(f"{self.url}: DELETE /leases → {response.status_code} {response.text[:300]}")

    async def ship(self, envelopes: list[dict]) -> list[dict]:
        """``POST /turns`` — one result per envelope, in order, each with its own ``status``."""
        body = json.dumps({"turns": envelopes}, default=wire_json_default)
        response = await self._send(
            lambda: self._http.post("/turns", content=body, headers={"Content-Type": "application/json"})
        )
        if response.status_code != 200:
            raise AggregateUnavailable(f"{self.url}: POST /turns → {response.status_code} {response.text[:300]}")
        results = response.json().get("results") or []
        if len(results) != len(envelopes):
            raise AggregateUnavailable(f"{self.url}: {len(results)} results for {len(envelopes)} turns")
        return results


# --------------------------------------------------------------------------------------
# The drain task
# --------------------------------------------------------------------------------------


class ReplicationDrain:
    """The background task of @nb/adr/0035. Construct, :meth:`start` inside the app lifespan,
    hand :meth:`nudge` to the database's commit hook, and on shutdown :meth:`stop` the loop then
    :meth:`drain_until` the deadline and :meth:`aclose` — which gives every held lease back."""

    def __init__(
        self,
        db: Database,
        client: AggregateClient,
        *,
        tables: list[dict],
        instance_id: str,
        interval_s: float,
        leases: ConversationLeases | NoLeases | None = None,
    ) -> None:
        self.db = db
        self.client = client
        self.tables = tables
        self.instance_id = instance_id
        self.interval_s = interval_s
        self.leases = leases if leases is not None else NoLeases()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake = asyncio.Event()
        self._draining = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._schema_registered = False
        self._stale_warned = False
        self._unavailable_logged = False

    # -- lifecycle -----------------------------------------------------------------------------

    def start(self) -> asyncio.Task:
        self._loop = asyncio.get_running_loop()
        self._wake.set()  # whatever the last run left queued ships first
        self._task = self._loop.create_task(self.run(), name="replication-drain")
        return self._task

    async def stop(self) -> None:
        """Cancel the sweep loop; a drain in flight finishes its batch first (the lock below)."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def aclose(self) -> None:
        """Release the conversation leases this instance holds (@nb/adr/0032: the previous owner
        has finished replicating) and close the client. After :meth:`drain_until`."""
        await self.leases.release_all()
        await self.client.aclose()

    def nudge(self, *_: object) -> None:
        """Wake the drain. Safe from any thread — this is what the commit hook calls."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._wake.set)

    async def run(self) -> None:
        backoff = self.interval_s
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                await self.drain()
            except AggregateUnavailable as exc:
                backoff = min(backoff * 2, BACKOFF_CEILING_S)
                if not self._unavailable_logged:
                    logger.warning("aggregate unavailable, retrying in %.0fs: %s", backoff, exc)
                    self._unavailable_logged = True
            except Exception:
                backoff = min(backoff * 2, BACKOFF_CEILING_S)
                logger.exception("replication drain failed; retrying in %.0fs", backoff)
            else:
                backoff = self.interval_s
                self._unavailable_logged = False
            await self._report_depth()

    async def drain_until(self, deadline_s: float) -> None:
        """The shutdown drain: ship everything queued within ``deadline_s``, then report what is
        left — the loss a SIGKILL would now cause (@nb/adr/0035)."""
        if deadline_s <= 0:
            return
        try:
            await asyncio.wait_for(self.drain(), timeout=deadline_s)
        except asyncio.TimeoutError:
            logger.warning("shutdown drain did not finish within %.0fs", deadline_s)
        except Exception as exc:
            logger.warning("shutdown drain failed: %s", exc)
        count, oldest = await self.db.aread(depth)
        if count:
            logger.warning("exiting with %d turn(s) still queued for the aggregate (oldest %s)", count, oldest)

    # -- one drain -----------------------------------------------------------------------------

    async def drain(self) -> int:
        """Ship the whole outbox in batches; returns how many turns were acknowledged. Raises
        :class:`AggregateUnavailable` when the aggregate is down — the caller backs off."""
        async with self._draining:
            if not self._schema_registered:
                await self.client.register_schema(self.tables)
                self._schema_registered = True
            shipped = 0
            while True:
                batch = await self.db.aread(lambda view: pending(view, DRAIN_BATCH_SIZE))
                if not batch:
                    return shipped
                acked, stalled = await self._ship_batch(batch)
                shipped += acked
                if stalled or len(batch) < DRAIN_BATCH_SIZE:
                    return shipped

    async def _ship_batch(self, batch: list[tuple[int, dict]]) -> tuple[int, bool]:
        """Ship one batch; returns ``(acknowledged, stalled)``. ``stalled`` is a turn whose
        conversation lease another instance holds: it and everything queued behind it stay for
        the next sweep, so per-conversation order holds across the handover."""
        envelopes = []
        stalled = False
        for outbox_id, row in batch:
            generation = await self.leases.generation_for(row["tenant"], row.get("conversation_id"))
            if generation is None:
                stalled = True
                break
            env = envelope_for(outbox_id, row, instance_id=self.instance_id, lease_generation=generation)
            env["blob_refs"] = await self._upload_blobs(env["tenant"], env["blob_refs"])
            envelopes.append(env)
        if not envelopes:
            return 0, stalled
        batch = batch[: len(envelopes)]
        results = await self.client.ship(envelopes)
        acked: list[int] = []
        held = 0
        for (outbox_id, _), env, result in zip(batch, envelopes, results, strict=True):
            status = result.get("status")
            if status in ("applied", "duplicate"):
                acked.append(outbox_id)
            elif status == "stale_lease":
                logger.warning(
                    "turn %s of conversation %s dropped: lease held by %s at generation %s",
                    env["turn_id"],
                    env["conversation_id"],
                    result.get("owner_instance"),
                    result.get("lease_generation"),
                )
                acked.append(outbox_id)
            elif status == "invalid":
                logger.error("turn %s dropped as invalid: %s", env["turn_id"], result.get("message"))
                acked.append(outbox_id)
            else:  # blobs_missing (bytes not there yet), error (the launcher's fault): keep, retry
                held += 1
                logger.warning(
                    "turn %s not acknowledged (%s): %s",
                    env["turn_id"],
                    status,
                    result.get("missing") or result.get("message"),
                )
        if acked:
            await self.db.awrite(lambda txn: acknowledge(txn, acked))
        if held:
            # Something at the head of the queue stays; a later batch must not overtake it.
            raise AggregateUnavailable(f"{held} turn(s) of the batch were not acknowledged")
        return len(acked), stalled

    async def _upload_blobs(self, tenant: str, refs: list[str]) -> list[str]:
        """PUT each ref's bytes from the local ``core/blobs`` row; returns the refs whose bytes
        the aggregate now holds (one erased since it was queued is left out, see the module doc)."""
        kept: list[str] = []
        for ref in refs:
            row = await self.db.aread(lambda view, ref=ref: view.get(BLOBS, (tenant, ref)))
            if row is None or row.get("data") is None:
                logger.warning("blob %s of tenant %s is no longer on disk; shipping without it", ref, tenant)
                continue
            digest = ref[len(BLOB_SCHEME) :] if ref.startswith(BLOB_SCHEME) else ref
            await self.client.put_blob(tenant, digest, row.get("media_type") or "", bytes(row["data"]))
            kept.append(ref)
        return kept

    # -- operator visibility -------------------------------------------------------------------

    async def _report_depth(self) -> None:
        count, oldest = await self.db.aread(depth)
        if not count or oldest is None:
            self._stale_warned = False
            return
        age = (datetime.now(timezone.utc) - oldest).total_seconds()
        if age > STALE_WARNING_S and not self._stale_warned:
            logger.warning("replication outbox: %d turn(s) queued, oldest %.0fs old", count, age)
            self._stale_warned = True


def build_drain(
    db: Database,
    schemas: Mapping[str, Schema],
    *,
    target: tuple[str, str],
    instance_id: str,
    interval_s: float,
    lease_ttl_s: int,
) -> ReplicationDrain:
    """Wire a drain for the aggregate at ``target = (url, token)``, stamping generations through
    the conversation lease it takes under ``instance_id``; the lifespan starts it."""
    url, token = target
    client = AggregateClient(url, token)
    return ReplicationDrain(
        db,
        client,
        tables=schema_tables(schemas),
        instance_id=instance_id,
        interval_s=interval_s,
        leases=ConversationLeases(client, instance_id, ttl_s=lease_ttl_s),
    )
