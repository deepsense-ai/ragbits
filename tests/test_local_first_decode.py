"""Pure-logic unit tests for the wire decoders of the local-first read path (no database, no
network): ``decode_key`` / ``decode_value`` are the inverse of ``drain.wire_key`` /
``drain.wire_json_default``, so the strongest assertions here are round trips."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone

import pytest
from rb2.db import KeyColumn, TableRef, TableSpec
from rb2.history.drain import wire_json_default, wire_key
from rb2.history.local_first import decode_key, decode_row, decode_value, merge

UTC = timezone.utc

MIXED = TableRef(
    "core",
    "mixed",
    spec=TableSpec("mixed", ("tenant", KeyColumn("seq", "int"), KeyColumn("digest", "bytes"))),
)
BARE = TableRef("core", "bare")


def _wire(value: object) -> object:
    """What the aggregate hands back: the value after a JSON round trip through the drain."""
    return json.loads(json.dumps(value, default=wire_json_default))


class TestDecodeKey:
    def test_each_column_kind_round_trips(self):
        key = ("t1", 42, b"\x00\xff\xfe raw")
        assert decode_key(MIXED, wire_key(key)) == key

    def test_bytes_column_decodes_unpadded_base64url(self):
        raw = b"\xfb\xff"  # base64url of this needs padding and uses '-' / '_'
        part = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        assert "=" not in part
        assert decode_key(MIXED, ["t", 1, part]) == ("t", 1, raw)

    def test_bytes_column_left_alone_when_not_a_string(self):
        # A non-string in a bytes slot is not the wire form; it passes through untouched.
        assert decode_key(MIXED, ["t", 1, None]) == ("t", 1, None)

    def test_str_and_int_columns_pass_through(self):
        assert decode_key(MIXED, ["AAAA", 7, "QUFBQQ"]) == ("AAAA", 7, b"AAAA")

    def test_no_spec_returns_the_list_as_a_tuple(self):
        assert decode_key(BARE, ["a", 1, "QUFBQQ"]) == ("a", 1, "QUFBQQ")

    def test_shorter_key_than_spec_is_truncated_not_padded(self):
        assert decode_key(MIXED, ["t"]) == ("t",)


class TestDecodeValue:
    def test_bytes_marker_round_trips(self):
        assert decode_value(_wire(b"\x01\x02binary")) == b"\x01\x02binary"

    def test_bytes_marker_with_non_string_payload_is_a_plain_dict(self):
        assert decode_value({"$bytes": 3}) == {"$bytes": 3}

    def test_bytes_marker_with_extra_keys_is_a_plain_dict(self):
        value = {"$bytes": "QUE=", "other": 1}
        assert decode_value(value) == value

    def test_nested_dicts_decode_by_field(self):
        when = datetime(2026, 8, 21, 12, 30, tzinfo=UTC)
        wire = _wire({"created_at": when, "payload": b"pl", "meta": {"updated_at": when, "name": "x"}})
        assert decode_value(wire) == {
            "created_at": when,
            "payload": b"pl",
            "meta": {"updated_at": when, "name": "x"},
        }

    def test_lists_decode_elements_without_a_field(self):
        when = datetime(2026, 1, 1, tzinfo=UTC)
        wire = _wire([b"a", {"created_at": when}, "2026-01-01T00:00:00+00:00", 5])
        decoded = decode_value(wire)
        assert decoded[0] == b"a"
        assert decoded[1] == {"created_at": when}
        # A bare ISO string inside a list carries no field name, so it stays text.
        assert decoded[2] == "2026-01-01T00:00:00+00:00"
        assert decoded[3] == 5

    def test_at_field_with_iso_string_becomes_aware_datetime(self):
        out = decode_value("2026-08-21T10:00:00+02:00", field="started_at")
        assert isinstance(out, datetime)
        assert out.tzinfo is not None

    def test_at_field_with_non_iso_string_stays_text(self):
        assert decode_value("not a date", field="created_at") == "not a date"

    def test_non_at_field_string_stays_text(self):
        assert decode_value("2026-08-21T10:00:00+00:00", field="title") == "2026-08-21T10:00:00+00:00"

    def test_string_without_field_stays_text(self):
        assert decode_value("2026-08-21T10:00:00+00:00") == "2026-08-21T10:00:00+00:00"

    @pytest.mark.parametrize("scalar", [None, True, 0, 1.5, "plain"])
    def test_scalars_pass_through(self, scalar):
        assert decode_value(scalar) == scalar


class TestDecodeRow:
    def test_row_decodes_key_and_value(self):
        when = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
        key = ("t", 9, b"\x10\x20")
        value = {"created_at": when, "blob": b"zz", "n": 1}
        row = {"key": wire_key(key), "value": _wire(value)}
        assert decode_row(MIXED, row) == (key, value)


class TestMerge:
    def test_local_wins_on_key_collision(self):
        local = [(("t", 2), {"src": "local"})]
        remote = [(("t", 2), {"src": "remote"}), (("t", 1), {"src": "remote"})]
        assert merge(local, remote) == [(("t", 1), {"src": "remote"}), (("t", 2), {"src": "local"})]

    def test_union_sorted_in_key_order(self):
        local = [(("t", 5), {"l": 5}), (("t", 1), {"l": 1})]
        remote = [(("t", 3), {"r": 3}), (("s", 9), {"r": 9})]
        assert [k for k, _ in merge(local, remote)] == [("s", 9), ("t", 1), ("t", 3), ("t", 5)]

    def test_empty_sides(self):
        assert merge([], []) == []
        assert merge([], [(("a",), {})]) == [(("a",), {})]
        assert merge([(("a",), {})], []) == [(("a",), {})]

    def test_accepts_any_iterable(self):
        assert merge(iter([(("b",), {"x": 1})]), (r for r in [(("a",), {"y": 2})])) == [
            (("a",), {"y": 2}),
            (("b",), {"x": 1}),
        ]
