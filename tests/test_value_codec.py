"""The codec wraps every persistence path on both record backends."""

import pytest
from rb2.db import Database, Schema, TableSpec, apply_schemas, pack_key, values


class BoundTestCodec:
    """An inspectable test transformation, deliberately not encryption."""

    def encode(self, table: str, key: bytes, value: bytes) -> bytes:
        return values.dumps({"table": table, "key": key, "payload": value[::-1]})

    def decode(self, table: str, key: bytes, value: bytes) -> bytes:
        envelope = values.loads(value)
        if envelope.get("table") != table or envelope.get("key") != key:
            raise ValueError("invalid row binding")
        return envelope["payload"][::-1]


@pytest.fixture
def encoded_db(storage_db):
    # The common fixture owns backend cleanup; production supplies this at open.
    storage_db._codec = BoundTestCodec()
    return storage_db


def test_scoped_writes_reads_and_outbox_use_codec(encoded_db):
    db = encoded_db
    apply_schemas(db, {"core": Schema(1, tables=[TableSpec("events", ("id",))])})

    def outbox(tx, journal, context):
        tx.put("core/outbox", ("pending",), {"changes": journal.changes})

    db.outbox_writer = outbox
    payload = {"text": "sensitive message", "blob": b"attachment bytes"}
    with db.write_sync("core") as tx:
        tx.scoped("core").put("core/events", ("a",), payload)
        assert tx.get("core/events", ("a",)) == payload
    with db.read() as tx:
        assert tx.get("core/events", ("a",)) == payload
        assert tx.prefix("core/events") == [(("a",), payload)]
        assert tx.last("core/events") == (("a",), payload)
        assert tx.get("core/outbox", ("pending",))["changes"][0][2] == payload
        for table in tx.tables():
            for key, raw in tx._txn.range(table, None, None, False, None):
                envelope = values.loads(raw)
                assert envelope["table"] == table
                assert envelope["key"] == key
                assert b"sensitive message" not in raw
                assert b"attachment bytes" not in raw


def test_codec_refuses_transplanted_value_on_get_and_range(encoded_db):
    with encoded_db.write_sync() as tx:
        tx.put("core/events", ("original",), {"secret": "value"})
        raw = tx._txn.get("core/events", pack_key("original"))
        tx._txn.put("core/events", pack_key("other"), raw)
    with encoded_db.read() as tx:
        with pytest.raises(ValueError, match="row binding"):
            tx.get("core/events", ("other",))
        with pytest.raises(ValueError, match="row binding"):
            tx.prefix("core/events")


def test_codec_failure_rolls_back_records_and_outbox(encoded_db):
    with encoded_db.write_sync() as tx:
        tx.create_table("core/events")
        tx.create_table("core/outbox")
    encoded_db.replicating = frozenset({"core/events"})

    def failing_outbox(tx, journal, context):
        tx.put("core/outbox", ("pending",), {"changes": journal.changes})
        # A bad existing row must fail closed, including inside write transactions.
        tx._txn.put("core/events", pack_key("broken"), values.dumps({"plaintext": True}))
        tx.get("core/events", ("broken",))

    encoded_db.outbox_writer = failing_outbox
    with pytest.raises(ValueError, match="row binding"), encoded_db.write_sync() as tx:
        tx.put("core/events", ("new",), {"secret": "value"})
    with encoded_db.read() as tx:
        assert tx.count("core/events") == 0
        assert tx.count("core/outbox") == 0


def test_codec_survives_database_reopen(tmp_path):
    path = tmp_path / "encoded.redb"
    db = Database.open(path, codec=BoundTestCodec())
    with db.write_sync() as tx:
        tx.put("core/events", ("a",), {"text": "persisted"})
    del tx
    db.close()
    reopened = Database.open(path, codec=BoundTestCodec())
    try:
        with reopened.read() as tx:
            assert tx.get("core/events", ("a",)) == {"text": "persisted"}
    finally:
        reopened.close()
