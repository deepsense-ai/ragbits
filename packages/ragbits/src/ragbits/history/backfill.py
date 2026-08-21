"""Backfill: an existing database, re-read as the turn envelopes the aggregate expects.

@nb/adr/0032 says an existing single-instance deployment "migrates by turning the aggregate on and
backfilling". Before the aggregate existed every row was written without a turn envelope, an
outbox row, or a lease, so a backfill has to *reconstruct* envelopes from the rows on disk. This
module does exactly that and nothing else: it walks every replicating table of every installed
module (``Schema.replicating``, @nb/adr/0036) and yields :class:`Envelope` objects, in an order
the aggregate can apply; a :class:`Sink` takes them from there.

How rows become envelopes — the grouping rules, decided in @nb/adr/0037:

* A row is **conversation-scoped** when its key has a ``conversation_id`` column. A
  conversation-scoped row with an integer ``turn_index`` — key column (``core/turns``,
  ``llm_calls``) or value field (``agui_events``, ``messages``) — belongs to the **reconstructed turn**
  ``backfill:<tenant>:<conversation_id>:<turn_index>``. Every other conversation-scoped row (the
  ``conversations`` row itself, ``conversation_blobs``, ``memory_journal``, shares, an extension's
  ``conversation_state``) rides the conversation's **snapshot envelope**,
  ``backfill:<tenant>:<conversation_id>:snapshot``, shipped *after* its turns so a reader that
  sees the conversation row sees the whole record behind it.
* Any other row is **scope-less** — tenant-wide (``core/blobs``, ``settings/user_settings``) or
  global (every ``auth`` table, which is tenant-less by design). Those ride **chunk envelopes**,
  ``backfill:<tenant>:<module>/<table>:<n>`` with ``conversation_id=None``, in key order, at most
  :data:`CHUNK_ROWS` rows each, and are shipped before any conversation so the users, blobs and
  settings a conversation refers to land first.
* Tenant is the key column ``tenant`` or ``tenant_id`` when there is one, else the value's
  ``tenant_id``, else ``None`` (global).
* Every backfill envelope carries ``lease_generation`` **0** — the pre-lease generation. A
  backfill runs against a stopped instance (every ``rb2.history`` command takes the file
  exclusively), so no live lease exists to fence against, and the aggregate accepts generation 0
  for a conversation that has no lease row.
* Blob refs: a turn cannot be told which blobs it introduced (``conversation_blobs`` is per
  conversation), so every ref the conversation links rides its snapshot envelope, and the
  snapshot is what waits for the bytes.

Turn ids are deterministic, so a re-run is idempotent end to end: the aggregate acknowledges a
known ``turn_id`` as a no-op (@nb/adr/0036), and nothing here keeps a cursor. Scoped by
``--tenant`` when a fleet migrates tenant by tenant.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from rb2.db import Database, ReadView, Schema, TableRef, TableSpec
from rb2.db.keys import pack_key, prefix_range

from .drain import wire_json_default
from .replication import enqueue_envelope
from .tables import BLOBS, CONVERSATION_BLOBS, CONVERSATIONS, CORE, CORE_SCHEMA

logger = logging.getLogger("history.backfill")

#: Rows per scope-less chunk envelope. Conversation envelopes are bounded by the turn itself;
#: a tenant's ``core/blobs`` or a global ``auth/users`` is not, and the aggregate applies an
#: envelope in one transaction, so the chunk is what keeps that transaction bounded.
CHUNK_ROWS = 500

#: Envelopes per ``Sink.ship`` call — the drain's batch size (@nb/adr/0035).
BATCH_ENVELOPES = 100

#: Rows read from the file per page while walking a table. Never the whole table at once.
PAGE_ROWS = 1_000

#: The generation every backfill envelope is appended under: before any lease was ever taken.
PRE_LEASE_GENERATION = 0

TURN_ID_PREFIX = "backfill"

_TENANT_COLUMNS = ("tenant", "tenant_id")


@dataclass
class Envelope:
    """One turn envelope as @nb/adr/0036 defines it, reconstructed from rows on disk.

    ``rows`` are ``{"table": "<module>/<table>", "key": {column: part}, "value": {...}}`` — the
    key already named by its columns, so the aggregate writes the typed table without knowing
    the module. ``conversation_id`` is ``None`` for a chunk envelope.
    """

    turn_id: str
    tenant: str | None
    conversation_id: str | None
    #: ``turn`` for a reconstructed turn, ``change`` for a snapshot or chunk (@nb/adr/0038).
    kind: str = "turn"
    lease_generation: int = PRE_LEASE_GENERATION
    rows: list[dict[str, Any]] = field(default_factory=list)
    blob_refs: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Sink(Protocol):
    """Where envelopes go. The production sink is the instance's own replication outbox —
    :class:`OutboxSink`: enqueue, start the instance, and the ordinary drain (:mod:`.drain`)
    ships them with its retries and blob uploads. :class:`JsonlSink` writes a bundle instead."""

    def ship(self, envelopes: list[Envelope]) -> None:
        """Hand over at most :data:`BATCH_ENVELOPES` envelopes, in apply order."""

    def put_blob(self, tenant: str, blob_ref: str, media_type: str, data: bytes) -> None:
        """Make a blob's bytes available before the envelope that references it ships."""


@dataclass
class BackfillReport:
    tenants: list[str | None] = field(default_factory=list)
    conversations: int = 0
    turn_envelopes: int = 0
    snapshot_envelopes: int = 0
    chunk_envelopes: int = 0
    rows: int = 0
    blobs: int = 0
    #: Rows of a conversation-scoped table whose conversation has no ``core/conversations`` row
    #: (erased without its gravestone, or written by a module on its own). They ship in a
    #: snapshot envelope like any other; the count is here so an operator sees them.
    orphan_conversations: int = 0
    #: Replicating tables the file does not hold — a module installed after the data was written.
    missing_tables: list[str] = field(default_factory=list)

    @property
    def envelopes(self) -> int:
        return self.turn_envelopes + self.snapshot_envelopes + self.chunk_envelopes

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "envelopes": self.envelopes}


def installed_schemas(extensions: Mapping[str, Any] | None = None) -> dict[str, Schema]:
    """Every module's schema exactly as the serving app applies them at boot: ``core``, ``auth``
    and each installed extension that declares one. ``extensions`` defaults to entry-point
    discovery, so the CLI sees the same modules the server it migrates did."""
    from rb2.auth import AUTH_SCHEMA

    from ..serve.extensions import discover_extensions

    schemas: dict[str, Schema] = {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA}
    for ext in (extensions if extensions is not None else discover_extensions()).values():
        if getattr(ext, "schema", None) is not None:
            schemas[ext.id] = ext.schema
    return schemas


def backfill(
    db: Database,
    sink: Sink,
    *,
    schemas: Mapping[str, Schema] | None = None,
    tenant: str | None = None,
    dry_run: bool = False,
) -> BackfillReport:
    """Reconstruct every envelope in the file and ship them in batches; returns the counts.

    Opens ONE read snapshot for the whole walk — the instance is stopped, and a snapshot is what
    makes the deterministic turn ids mean the same thing from the first batch to the last.
    ``dry_run`` walks and counts without touching the sink.
    """
    schemas = schemas if schemas is not None else installed_schemas()
    report = BackfillReport()
    with db.read() as view:
        batch: list[Envelope] = []

        def emit(env: Envelope) -> None:
            report.rows += len(env.rows)
            batch.append(env)
            if len(batch) >= BATCH_ENVELOPES:
                flush()

        def flush() -> None:
            if batch and not dry_run:
                sink.ship(list(batch))
            batch.clear()

        present = set(view.tables())
        specs = _replicating(schemas)
        report.missing_tables = sorted(t.full for t, _ in specs if t.full not in present)
        specs = [(ref, spec) for ref, spec in specs if ref.full in present]

        chunked = [(ref, spec) for ref, spec in specs if "conversation_id" not in spec.key_names]
        scoped = [(ref, spec) for ref, spec in specs if "conversation_id" in spec.key_names]

        # Blob bytes first: an envelope that references a blob may only be acknowledged once the
        # bytes are there (@nb/adr/0036), and the blob rows themselves ship in the chunks below.
        for key, row in _walk(view, BLOBS, tenant_prefix=tenant):
            if row.get("storage") == "redb" and row.get("data") is not None:
                report.blobs += 1
                if not dry_run:
                    sink.put_blob(key[0], key[1], row.get("media_type", ""), row["data"])

        for ref, spec in chunked:
            for env in _chunk_envelopes(view, ref, spec, tenant):
                report.chunk_envelopes += 1
                _note_tenant(report, env.tenant)
                emit(env)

        for conv_tenant, conversation_id, known in _conversations(view, scoped, tenant):
            report.conversations += 1
            _note_tenant(report, conv_tenant)
            if not known:
                report.orphan_conversations += 1
            turns, snapshot = _conversation_envelopes(view, scoped, conv_tenant, conversation_id)
            for env in turns:
                report.turn_envelopes += 1
                emit(env)
            if snapshot.rows:
                report.snapshot_envelopes += 1
                emit(snapshot)
        flush()
    return report


def _note_tenant(report: BackfillReport, tenant: str | None) -> None:
    if tenant not in report.tenants:
        report.tenants.append(tenant)


# --- walking -----------------------------------------------------------------------------------


def _replicating(schemas: Mapping[str, Schema]) -> list[tuple[TableRef, TableSpec]]:
    return [
        (TableRef(module_id, spec.name, spec=spec), spec)
        for module_id in sorted(schemas)
        for spec in schemas[module_id].replicating
    ]


def _walk(
    view: ReadView,
    table: TableRef,
    *parts: Any,
    tenant_prefix: str | None = None,
) -> Iterator[tuple[tuple, dict]]:
    """Every row under a key prefix, paged — a table is never read whole. ``tenant_prefix``
    narrows a table whose FIRST key column is a tenant column; a table keyed otherwise is walked
    in full and filtered by the caller."""
    spec = table.spec
    if tenant_prefix is not None and spec is not None and spec.key_names[0] in _TENANT_COLUMNS:
        parts = (tenant_prefix, *parts)
    hi = prefix_range(*parts)[1] if parts else None
    page = view.prefix(table, *parts, limit=PAGE_ROWS)
    while page:
        yield from page
        if len(page) < PAGE_ROWS:
            return
        # ``lo`` is inclusive, so the next page is anchored on the last key seen and that one
        # row dropped — one duplicate read per page beats guessing at the next packed key.
        page = view.range(table, lo=pack_key(*page[-1][0]), hi=hi, limit=PAGE_ROWS + 1)[1:]


def _tenant_of(spec: TableSpec, key: tuple, value: dict) -> str | None:
    for column in _TENANT_COLUMNS:
        if column in spec.key_names:
            return key[spec.key_names.index(column)]
    for column in ("tenant_id", "tenant"):
        if value.get(column) is not None:
            return str(value[column])
    return None


def _turn_index_of(spec: TableSpec, key: tuple, value: dict) -> int | None:
    """The turn a conversation-scoped row was written in: a ``turn_index`` key column
    (``core/turns``, ``llm_calls``) or value field (``agui_events``, ``messages``); ``None`` for
    a row that belongs to the conversation as a whole."""
    if "turn_index" in spec.key_names:
        candidate = key[spec.key_names.index("turn_index")]
    else:
        candidate = value.get("turn_index")
    return candidate if isinstance(candidate, int) and not isinstance(candidate, bool) else None


def _row(ref: TableRef, spec: TableSpec, key: tuple, value: dict) -> dict[str, Any]:
    return {"table": ref.full, "key": dict(zip(spec.key_names, key, strict=True)), "value": value}


def _chunk_envelopes(view: ReadView, ref: TableRef, spec: TableSpec, tenant: str | None) -> Iterator[Envelope]:
    """Scope-less rows of one table, chunked per tenant in key order."""
    open_chunks: dict[str | None, Envelope] = {}
    chunk_no: dict[str | None, int] = {}

    def start(row_tenant: str | None) -> Envelope:
        n = chunk_no.get(row_tenant, 0)
        chunk_no[row_tenant] = n + 1
        tenant_part = row_tenant if row_tenant is not None else "-"
        return Envelope(
            turn_id=f"{TURN_ID_PREFIX}:{tenant_part}:{ref.full}:{n}",
            tenant=row_tenant,
            conversation_id=None,
            kind="change",
        )

    for key, value in _walk(view, ref, tenant_prefix=tenant):
        row_tenant = _tenant_of(spec, key, value)
        if tenant is not None and row_tenant not in (tenant, None):
            continue
        env = open_chunks.get(row_tenant)
        if env is None:
            env = open_chunks[row_tenant] = start(row_tenant)
        env.rows.append(_row(ref, spec, key, value))
        if len(env.rows) >= CHUNK_ROWS:
            yield open_chunks.pop(row_tenant)
    yield from (env for env in open_chunks.values() if env.rows)


def _conversations(
    view: ReadView, scoped: list[tuple[TableRef, TableSpec]], tenant: str | None
) -> Iterator[tuple[str | None, str, bool]]:
    """``(tenant, conversation_id, known)`` for every conversation any scoped table mentions:
    the ``core/conversations`` rows first, in key order, then orphans other tables hold."""
    seen: set[tuple[str | None, str]] = set()
    for key, _ in _walk(view, CONVERSATIONS, tenant_prefix=tenant):
        seen.add((key[0], key[1]))
        yield key[0], key[1], True
    for ref, spec in scoped:
        if ref == CONVERSATIONS:
            continue
        conv_at = spec.key_names.index("conversation_id")
        for key, value in _walk(view, ref, tenant_prefix=tenant):
            row_tenant = _tenant_of(spec, key, value)
            if tenant is not None and row_tenant != tenant:
                continue
            ident = (row_tenant, key[conv_at])
            if ident not in seen:
                seen.add(ident)
                yield row_tenant, key[conv_at], False


def _conversation_envelopes(
    view: ReadView,
    scoped: list[tuple[TableRef, TableSpec]],
    tenant: str | None,
    conversation_id: str,
) -> tuple[list[Envelope], Envelope]:
    """The reconstructed turns of one conversation, in turn order, and its snapshot envelope."""
    tenant_part = tenant if tenant is not None else "-"
    turns: dict[int, Envelope] = {}
    snapshot = Envelope(
        turn_id=f"{TURN_ID_PREFIX}:{tenant_part}:{conversation_id}:snapshot",
        tenant=tenant,
        conversation_id=conversation_id,
        kind="change",
    )
    for ref, spec in scoped:
        names = spec.key_names
        # Only a table keyed (tenant, conversation_id, ...) can be prefix-scanned; any other
        # shape is walked and filtered.
        if names[:2] in (("tenant", "conversation_id"), ("tenant_id", "conversation_id")) and tenant is not None:
            rows = _walk(view, ref, tenant, conversation_id)
        else:
            conv_at = names.index("conversation_id")
            rows = (
                (k, v)
                for k, v in _walk(view, ref)
                if k[conv_at] == conversation_id and _tenant_of(spec, k, v) == tenant
            )
        for key, value in rows:
            turn_index = _turn_index_of(spec, key, value)
            if turn_index is not None:
                env = turns.get(turn_index)
                if env is None:
                    env = turns[turn_index] = Envelope(
                        turn_id=f"{TURN_ID_PREFIX}:{tenant_part}:{conversation_id}:{turn_index}",
                        tenant=tenant,
                        conversation_id=conversation_id,
                    )
                env.rows.append(_row(ref, spec, key, value))
            else:
                snapshot.rows.append(_row(ref, spec, key, value))
                if ref == CONVERSATION_BLOBS and value.get("link"):
                    snapshot.blob_refs.append(key[2])
    return [turns[i] for i in sorted(turns)], snapshot


# --- the bundle sink -----------------------------------------------------------------------------


class JsonlSink:
    """A backfill **bundle** on disk: one envelope per line in ``<path>``, blob bytes beside it
    under ``<path>.blobs/<tenant>/<ref>`` with a ``.json`` sidecar naming the media type. Values
    are JSON with datetimes as ISO-8601 and bytes as ``{"$bytes": <base64>}``. What an operator
    hands to the aggregate's importer, and what a test can diff."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.blob_dir = self.path.with_name(self.path.name + ".blobs")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("w", encoding="utf-8")

    def ship(self, envelopes: list[Envelope]) -> None:
        for env in envelopes:
            self._fh.write(json.dumps(env.as_dict(), default=_json_default, ensure_ascii=False))
            self._fh.write("\n")
        self._fh.flush()

    def put_blob(self, tenant: str, blob_ref: str, media_type: str, data: bytes) -> None:
        target = self.blob_dir / tenant / blob_ref.replace("/", "_")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.with_suffix(target.suffix + ".json").write_text(
            json.dumps({"blob_ref": blob_ref, "media_type": media_type, "byte_size": len(data)})
        )

    def close(self) -> None:
        self._fh.close()


class OutboxSink:
    """The migration path of @nb/adr/0037: envelopes go into the file's own
    ``core/replication_outbox``, and the drain ships them once the instance starts — with the
    same blob uploads, retries and acknowledgements a live turn gets. ``put_blob`` is a no-op:
    the bytes are already in this file's ``core/blobs`` rows, which is where the drain reads
    them from at ship time.

    Each ``ship`` is one write transaction, so a batch lands whole or not at all; the ids keep
    the outbox's monotonic order, so the backfill's apply order (chunks, then each conversation's
    turns, then its snapshot) is the order the drain ships in. A re-run enqueues the same
    deterministic turn ids again, and the aggregate acknowledges the repeats as duplicates.
    """

    def __init__(self, db: Database) -> None:
        self.db = db
        self.enqueued = 0

    def ship(self, envelopes: list[Envelope]) -> None:
        with self.db.write_sync(CORE.module_id) as txn:
            for env in envelopes:
                enqueue_envelope(
                    txn,
                    turn_id=env.turn_id,
                    kind=env.kind,
                    tenant=env.tenant,
                    conversation_id=env.conversation_id,
                    rows=[{"table": r["table"], "key": list(r["key"].values()), "value": r["value"]} for r in env.rows],
                    blob_refs=env.blob_refs,
                )
        self.enqueued += len(envelopes)

    def put_blob(self, tenant: str, blob_ref: str, media_type: str, data: bytes) -> None:
        return None

    def close(self) -> None:
        return None


_json_default = wire_json_default
