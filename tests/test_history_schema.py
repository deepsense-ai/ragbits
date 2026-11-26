"""Schema-level guarantees over the embedded database.

The old file pinned Postgres mechanics (index existence, a CHECK constraint). Their new-model
equivalents: ``apply_schemas`` is idempotent boot DDL with per-module format versions — a fresh
install stamps, a re-apply is a no-op, an upgrade runs the module's hook, and a *downgrade is
refused* (older code must never run on a newer database). The blobs "must carry its bytes" CHECK
became a read-path refusal: a row without inline bytes reads as "stored off-database".
"""

from __future__ import annotations

import pytest
from rb2.db import Database, Schema, TableSpec, apply_schemas
from rb2.db.schema import SchemaVersionError
from rb2.history.blobs import RecordBlobStore
from rb2.history.tables import BLOBS, CORE_SCHEMA, now_utc


@pytest.fixture()
def fresh_db(tmp_path) -> Database:
    return Database.open(tmp_path / "schema.redb")


def test_apply_schemas_stamps_then_reapplies_as_noop(fresh_db):
    actions = apply_schemas(fresh_db, {"core": CORE_SCHEMA})
    assert actions == {"core": f"initialized at v{CORE_SCHEMA.version}"}
    # The boot DDL is idempotent — every server start re-applies the same declaration.
    assert apply_schemas(fresh_db, {"core": CORE_SCHEMA}) == {"core": f"current (v{CORE_SCHEMA.version})"}


def test_apply_schemas_refuses_a_downgrade(fresh_db):
    """A database written by newer code must refuse to boot under older code, not corrupt it —
    the new-model replacement for the old schema-checksum ledger."""
    apply_schemas(fresh_db, {"m": Schema(version=2, tables=[TableSpec("t", key=("k",))])})
    with pytest.raises(SchemaVersionError, match="newer"):
        apply_schemas(fresh_db, {"m": Schema(version=1, tables=[TableSpec("t", key=("k",))])})


def test_apply_schemas_runs_the_upgrade_hook_once(fresh_db):
    apply_schemas(fresh_db, {"m": Schema(version=1, tables=[TableSpec("t", key=("k",))])})
    with fresh_db.write_sync("m") as txn:
        txn.put("m/t", ("k",), {"v": 1})

    upgraded_from: list[int] = []

    def upgrade(view, from_version: int) -> None:
        upgraded_from.append(from_version)
        row = view.get("m/t", ("k",))
        row["v"] = 2
        view.put("m/t", ("k",), row)

    v2 = Schema(version=2, tables=[TableSpec("t", key=("k",))], upgrade=upgrade)
    assert apply_schemas(fresh_db, {"m": v2}) == {"m": "upgraded v1 -> v2"}
    assert upgraded_from == [1]
    with fresh_db.read() as view:
        assert view.get("m/t", ("k",)) == {"v": 2}
    # The stamp landed, so the next boot is a no-op — the hook must not run twice.
    assert apply_schemas(fresh_db, {"m": v2}) == {"m": "current (v2)"}
    assert upgraded_from == [1]


def test_apply_schemas_refuses_a_versionless_upgrade(fresh_db):
    apply_schemas(fresh_db, {"m": Schema(version=1, tables=[TableSpec("t", key=("k",))])})
    with pytest.raises(SchemaVersionError, match="no upgrade path"):
        apply_schemas(fresh_db, {"m": Schema(version=2, tables=[TableSpec("t", key=("k",))])})


def test_blob_without_inline_bytes_reads_as_stored_off_database(db_conn, tenant):
    # storage='gcs' rows legitimately carry no bytes (addressed by uri); the local read path
    # must refuse them loudly instead of returning None-as-bytes.
    with db_conn.write_sync() as txn:
        txn.put(
            BLOBS,
            (tenant, "blob://" + "0" * 64),
            {
                "media_type": "text/plain",
                "byte_size": 0,
                "storage": "gcs",
                "uri": "gs://bucket/key",
                "data": None,
                "created_at": now_utc(),
            },
        )
    with pytest.raises(KeyError, match="off-database"):
        RecordBlobStore(db_conn).get("blob://" + "0" * 64, tenant_id=tenant)


@pytest.mark.parametrize("module", ["connections", "feedback", "permissions"])
@pytest.mark.parametrize("existing_version", [None, 1])
def test_extension_requires_v2_schema(fresh_db, module, existing_version):
    from rb2.connections.store import SCHEMA as connections
    from rb2.feedback.store import SCHEMA as feedback
    from rb2.permissions.store import SCHEMA as permissions

    schema = {"connections": connections, "feedback": feedback, "permissions": permissions}[module]
    if existing_version is None:
        assert apply_schemas(fresh_db, {module: schema}) == {module: "initialized at v2"}
        assert apply_schemas(fresh_db, {module: schema}) == {module: "current (v2)"}
    else:
        old = {module: Schema(version=1, tables=[])}
        apply_schemas(fresh_db, old)
        with pytest.raises(SchemaVersionError, match="no upgrade path from v1 to v2"):
            apply_schemas(fresh_db, {module: schema})
        assert apply_schemas(fresh_db, old) == {module: "current (v1)"}
