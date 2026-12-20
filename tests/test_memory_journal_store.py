"""DB round-trips for the snapshot-SDK memory journal.

Runs on the shared embedded-database ``db_conn`` fixture. Payloads are synthetic JSON array
chunks — the store never interprets deeper than "parse, concatenate", so no SDK is involved.
"""

from __future__ import annotations

import json

import pytest
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.tables import MEMORY_JOURNAL


def _chunk(*labels: str) -> bytes:
    return json.dumps([{"role": "user", "content": label} for label in labels]).encode()


def _labels(blob: bytes) -> list[str]:
    return [item["content"] for item in json.loads(blob)]


class XorCipher:
    """Test-only toy cipher: enough to prove the seam (payload column holds non-plaintext,
    the roundtrip works, and enabling it touched zero schema/store code). NOT cryptography."""

    def _key(self, tenant_id: str, conversation_id: str) -> bytes:
        return f"{tenant_id}:{conversation_id}".encode()

    def encrypt(self, data: bytes, *, tenant_id: str, conversation_id: str) -> bytes:
        key = self._key(tenant_id, conversation_id)
        return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))

    decrypt = encrypt  # XOR is its own inverse


def test_entries_roundtrip_in_order(db_conn, tenant):
    journal = MemoryJournalStore(db_conn)
    assert journal.materialize(tenant, "c1") is None  # empty journal -> caller falls back
    assert journal.head_seq(tenant, "c1") is None

    assert journal.append_entry(tenant, "c1", _chunk("turn 0")) == 0
    assert journal.append_entry(tenant, "c1", _chunk("turn 1a", "turn 1b")) == 1
    assert journal.append_entry(tenant, "c1", _chunk("turn 2")) == 2

    blob, head = journal.materialize(tenant, "c1")
    assert _labels(blob) == ["turn 0", "turn 1a", "turn 1b", "turn 2"]
    assert head == 2 and journal.head_seq(tenant, "c1") == 2


def test_checkpoint_restarts_materialization_and_keeps_prior_rows(db_conn, tenant):
    journal = MemoryJournalStore(db_conn)
    journal.append_entry(tenant, "c1", _chunk("old 0"))
    journal.append_entry(tenant, "c1", _chunk("old 1"))
    journal.append_checkpoint(tenant, "c1", _chunk("summary", "recent"))  # e.g. a compaction
    journal.append_entry(tenant, "c1", _chunk("new 3"))

    blob, head = journal.materialize(tenant, "c1")
    assert _labels(blob) == ["summary", "recent", "new 3"]  # starts at the checkpoint
    assert head == 3

    with db_conn.read() as view:  # pre-checkpoint rows stay until retention/erasure
        assert len(view.prefix(MEMORY_JOURNAL, tenant)) == 4


def test_up_to_seq_rewinds_to_an_earlier_state(db_conn, tenant):
    journal = MemoryJournalStore(db_conn)
    journal.append_entry(tenant, "c1", _chunk("turn 0"))
    journal.append_entry(tenant, "c1", _chunk("turn 1"))
    journal.append_checkpoint(tenant, "c1", _chunk("compacted"))
    journal.append_entry(tenant, "c1", _chunk("turn 3"))

    assert _labels(journal.materialize(tenant, "c1", up_to_seq=1)[0]) == ["turn 0", "turn 1"]
    assert _labels(journal.materialize(tenant, "c1", up_to_seq=2)[0]) == ["compacted"]
    assert _labels(journal.materialize(tenant, "c1")[0]) == ["compacted", "turn 3"]


def test_journal_is_tenant_scoped_and_seq_unique_per_conversation(db_conn, tenant, tenant2):
    journal = MemoryJournalStore(db_conn)
    journal.append_entry(tenant, "c1", _chunk("mine"))
    assert MemoryJournalStore(db_conn).materialize(tenant2, "c1") is None
    # same conversation id under another tenant starts its own seq space at 0
    assert MemoryJournalStore(db_conn).append_entry(tenant2, "c1", _chunk("theirs")) == 0


def test_cipher_seam_stores_no_plaintext_and_roundtrips(db_conn, tenant):
    journal = MemoryJournalStore(db_conn, cipher=XorCipher())
    journal.append_entry(tenant, "c1", _chunk("secret salary data"))

    with db_conn.read() as view:
        raw = bytes(view.get(MEMORY_JOURNAL, (tenant, "c1", 0))["payload"])
    assert b"secret salary data" not in raw  # the stored payload is opaque

    blob, _ = journal.materialize(tenant, "c1")
    assert _labels(blob) == ["secret salary data"]  # ...but the roundtrip is lossless

    # the wrong cipher (here: none) cannot read it — json.loads fails loudly, no silent garbage
    with pytest.raises(Exception):
        MemoryJournalStore(db_conn).materialize(tenant, "c1")


def test_delete_conversation_wipes_only_that_conversation(db_conn, tenant):
    journal = MemoryJournalStore(db_conn)
    journal.append_entry(tenant, "c1", _chunk("a"))
    journal.append_entry(tenant, "c2", _chunk("b"))
    assert journal.delete_conversation(tenant, "c1") == 1
    assert journal.materialize(tenant, "c1") is None
    assert _labels(journal.materialize(tenant, "c2")[0]) == ["b"]


async def test_format_check_only_considers_active_stamped_entries(db_conn, tenant):
    from rb2.history.memory_journal import MemoryFormatMismatch

    journal = MemoryJournalStore(db_conn)
    journal.append_entry(tenant, "c1", _chunk("old"), sdk="previous")
    journal.append_checkpoint(tenant, "c1", _chunk("start"), sdk="current", sdk_version="1")
    journal.append_entry(tenant, "c1", _chunk("unstamped"))
    journal.append_entry(tenant, "c1", _chunk("new"), sdk="current", sdk_version="2")
    blob, _ = await journal.amaterialize(tenant, "c1", expected_sdk="current")
    assert _labels(blob) == ["start", "unstamped", "new"]
    with pytest.raises(MemoryFormatMismatch):
        await journal.amaterialize(tenant, "c1", expected_sdk="previous")
    with pytest.raises(MemoryFormatMismatch):
        await journal.amaterialize(tenant, "c1", up_to_seq=0, expected_sdk="current")
