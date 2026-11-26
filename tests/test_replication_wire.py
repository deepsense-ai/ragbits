"""Pure wire-format helpers of the replication path (no database, no network, no async).

Covers ``tenant_of`` / ``_wire_rows`` / ``strip_blob_bytes`` in ``rb2.history.replication`` and
``wire_key`` / ``wire_json_default`` / ``schema_tables`` / ``envelope_for`` in ``rb2.history.drain``.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from rb2.db import KeyColumn, Schema, TableSpec
from rb2.history.drain import envelope_for, schema_tables, wire_json_default, wire_key
from rb2.history.replication import _wire_rows, strip_blob_bytes, tenant_of
from rb2.history.tables import BLOBS, CONVERSATION_BLOBS, TURNS


class TestTenantOf:
    def test_key_column_named_tenant_wins(self):
        spec = TableSpec("t", key=("tenant", "id"))
        # The key column wins even when the value disagrees and a default is given.
        assert tenant_of(spec, ("acme", "x"), {"tenant": "other"}, "fallback") == "acme"

    def test_key_column_named_tenant_id_at_any_position(self):
        spec = TableSpec("t", key=("id", "tenant_id"))
        assert tenant_of(spec, ("x", "acme"), None, None) == "acme"

    def test_spec_without_tenant_column_falls_through_to_value(self):
        spec = TableSpec("t", key=("id",))
        assert tenant_of(spec, ("x",), {"tenant_id": 42}, "fallback") == "42"

    def test_none_spec_reads_value_then_default(self):
        assert tenant_of(None, ("x",), {"tenant": "acme"}, "fallback") == "acme"
        assert tenant_of(None, ("x",), {"other": "v"}, "fallback") == "fallback"

    def test_value_tenant_is_stringified(self):
        assert tenant_of(None, (), {"tenant": 7}, None) == "7"

    def test_value_none_tenant_is_skipped(self):
        # An explicit ``None`` in the value is "not set", not a tenant named "None".
        assert tenant_of(None, (), {"tenant": None, "tenant_id": None}, "fallback") == "fallback"

    def test_none_value_and_empty_value_use_default(self):
        assert tenant_of(None, (), None, "fallback") == "fallback"
        assert tenant_of(None, (), {}, "fallback") == "fallback"

    def test_global_row_resolves_to_none(self):
        assert tenant_of(None, ("u1",), {"name": "root"}, None) is None


class TestWireRows:
    def test_plain_change_passes_through_with_list_key(self):
        rows, refs = _wire_rows([(TURNS.full, ("acme", "c1", 0), {"a": 1})])
        assert rows == [{"table": TURNS.full, "key": ["acme", "c1", 0], "value": {"a": 1}}]
        assert refs == []

    def test_blob_row_is_stripped_and_ref_collected(self):
        value = {"media_type": "image/png", "data": b"\x89PNG", "storage": "local"}
        rows, refs = _wire_rows([(BLOBS.full, ("acme", "blob://abc"), value)])
        assert rows == [
            {
                "table": BLOBS.full,
                "key": ["acme", "blob://abc"],
                "value": {"media_type": "image/png", "storage": "aggregate"},
            }
        ]
        assert refs == ["blob://abc"]
        # The caller's row is not mutated.
        assert value["data"] == b"\x89PNG"

    def test_blob_delete_collects_nothing(self):
        rows, refs = _wire_rows([(BLOBS.full, ("acme", "blob://abc"), None)])
        assert rows == [{"table": BLOBS.full, "key": ["acme", "blob://abc"], "value": None}]
        assert refs == []

    def test_conversation_blob_link_collects_ref_but_mention_does_not(self):
        rows, refs = _wire_rows(
            [
                (CONVERSATION_BLOBS.full, ("acme", "c1", "blob://linked"), {"link": True, "mention": False}),
                (CONVERSATION_BLOBS.full, ("acme", "c1", "blob://mentioned"), {"link": False, "mention": True}),
                (CONVERSATION_BLOBS.full, ("acme", "c1", "blob://gone"), None),
            ]
        )
        assert [r["value"] for r in rows] == [{"link": True, "mention": False}, {"link": False, "mention": True}, None]
        assert refs == ["blob://linked"]

    def test_refs_are_deduplicated_and_sorted(self):
        _, refs = _wire_rows(
            [
                (BLOBS.full, ("acme", "blob://zzz"), {"data": b""}),
                (CONVERSATION_BLOBS.full, ("acme", "c1", "blob://aaa"), {"link": True}),
                (CONVERSATION_BLOBS.full, ("acme", "c2", "blob://zzz"), {"link": True}),
            ]
        )
        assert refs == ["blob://aaa", "blob://zzz"]

    def test_empty_change_list(self):
        assert _wire_rows([]) == ([], [])


class TestStripBlobBytes:
    def test_drops_data_and_marks_storage(self):
        row = {"media_type": "text/plain", "byte_size": 3, "data": b"abc", "storage": "local", "uri": None}
        assert strip_blob_bytes(row) == {
            "media_type": "text/plain",
            "byte_size": 3,
            "storage": "aggregate",
            "uri": None,
        }
        assert "data" in row  # original untouched

    def test_row_without_data_still_gets_storage(self):
        assert strip_blob_bytes({"media_type": "x"}) == {"media_type": "x", "storage": "aggregate"}


class TestWireKey:
    def test_str_and_int_pass_through(self):
        assert wire_key(("acme", "c1", 3)) == ["acme", "c1", 3]
        assert wire_key(["acme", 0]) == ["acme", 0]

    def test_bytes_become_unpadded_base64url(self):
        # b"\xfb\xff" is "+/8=" in standard base64; urlsafe and unpadded it is "-_8".
        assert wire_key((b"\xfb\xff",)) == ["-_8"]
        assert wire_key((bytearray(b"\xfb\xff"), "x")) == ["-_8", "x"]

    def test_empty_key(self):
        assert wire_key(()) == []


class TestWireJsonDefault:
    def test_datetime_is_iso8601(self):
        dt = datetime(2026, 8, 21, 12, 30, 15, 123456, tzinfo=timezone.utc)
        assert wire_json_default(dt) == "2026-08-21T12:30:15.123456+00:00"

    def test_bytes_and_bytearray_are_tagged_base64(self):
        assert wire_json_default(b"hi") == {"$bytes": "aGk="}
        assert wire_json_default(bytearray(b"hi")) == {"$bytes": "aGk="}

    def test_unsupported_type_raises_type_error(self):
        with pytest.raises(TypeError, match="cannot serialise set"):
            wire_json_default({1, 2})

    def test_usable_as_json_dumps_default(self):
        import json

        out = json.dumps({"at": datetime(2026, 1, 1, tzinfo=timezone.utc), "raw": b"\x00"}, default=wire_json_default)
        assert json.loads(out) == {"at": "2026-01-01T00:00:00+00:00", "raw": {"$bytes": "AA=="}}


class TestSchemaTables:
    def test_lists_only_replicating_tables_with_column_kinds(self):
        schema_a = Schema(
            version=1,
            tables=[
                TableSpec("rows", key=("tenant", KeyColumn("n", "int"))),
                TableSpec("index", key=("tenant",), replicate=False),
            ],
        )
        schema_b = Schema(version=2, tables=[TableSpec("things", key=("id",))])
        assert schema_tables({"mod_a": schema_a, "mod_b": schema_b}) == [
            {
                "module": "mod_a",
                "table": "rows",
                "key": [{"name": "tenant", "kind": "str"}, {"name": "n", "kind": "int"}],
            },
            {"module": "mod_b", "table": "things", "key": [{"name": "id", "kind": "str"}]},
        ]

    def test_empty_schemas(self):
        assert schema_tables({}) == []
        assert schema_tables({"m": Schema(version=1, tables=[])}) == []


class TestEnvelopeFor:
    def test_exact_envelope_shape(self):
        row = {
            "turn_id": "t-1",
            "kind": "change",
            "tenant": "acme",
            "conversation_id": "c1",
            "rows": [{"table": "core/turns", "key": ("acme", "c1", 0, b"\xfb\xff"), "value": {"x": 1}}],
            "blob_refs": ("blob://a",),
        }
        env = envelope_for(17, row, instance_id="inst-9", lease_generation=3)
        assert env == {
            "turn_id": "t-1",
            "kind": "change",
            "tenant": "acme",
            "conversation_id": "c1",
            "instance_id": "inst-9",
            "lease_generation": 3,
            "seq": 17,
            "rows": [{"table": "core/turns", "key": ["acme", "c1", 0, "-_8"], "value": {"x": 1}}],
            "blob_refs": ["blob://a"],
        }

    def test_defaults_for_conversation_tenant_and_blob_refs(self):
        row = {"turn_id": "t-2", "kind": "turn", "tenant": None, "rows": []}
        env = envelope_for(1, row, instance_id="i", lease_generation=0)
        assert env["kind"] == "turn"
        assert env["tenant"] == ""
        assert env["conversation_id"] is None
        assert env["rows"] == []
        assert env["blob_refs"] == []
        assert env["seq"] == 1

    def test_a_missing_kind_is_refused(self):
        with pytest.raises(KeyError, match="kind"):
            envelope_for(1, {"turn_id": "t", "tenant": None, "rows": []}, instance_id="i", lease_generation=0)

    def test_blob_refs_none_becomes_empty_list(self):
        row = {"turn_id": "t-3", "kind": "turn", "tenant": "acme", "rows": [], "blob_refs": None}
        assert envelope_for(2, row, instance_id="i", lease_generation=1)["blob_refs"] == []
