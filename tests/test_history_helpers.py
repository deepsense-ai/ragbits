"""Pure-logic unit tests (no database, no network) — always run, including in CI."""

from __future__ import annotations

import uuid

from rb2.history.blobs import BLOB_SCHEME, extract_blob_refs, is_blob_ref, make_ref
from rb2.history.stores.claude_store import _as_uuid
from rb2.history.stores.claude_store import _extract_text as claude_text
from rb2.history.stores.openai_store import _columns as openai_columns
from rb2.history.stores.openai_store import _extract_text as openai_text
from rb2.history.stores.pydantic_store import _extract_text as pydantic_text


class TestBlobRef:
    def test_content_addressed_and_deterministic(self):
        ref = make_ref(b"hello")
        assert ref.startswith(BLOB_SCHEME)
        assert is_blob_ref(ref)
        assert make_ref(b"hello") == ref
        assert make_ref(b"world") != ref

    def test_is_blob_ref_false_for_urls(self):
        assert not is_blob_ref("https://example.com/x.png")
        assert not is_blob_ref("data:image/png;base64,AAAA")

    def test_extract_blob_refs_finds_both_wire_forms(self):
        # Payload text can carry our own scheme or the download route's URL form; both must
        # normalise to blob://<sha> so the GC's reference index stays complete.
        sha = make_ref(b"payload bytes").removeprefix(BLOB_SCHEME)
        payload = {
            "events": [
                {"delta": f"see blob://{sha}"},
                {"value": {"attachments": [{"url": f"/blobs/{sha}"}]}},
            ]
        }
        assert extract_blob_refs(payload) == {f"{BLOB_SCHEME}{sha}"}
        assert extract_blob_refs({"delta": "no refs here"}) == set()


class TestOpenAIExtraction:
    def test_function_call_columns(self):
        cols = openai_columns(
            {"type": "function_call", "name": "get_weather", "call_id": "c1", "id": "fc1", "status": "completed"}
        )
        assert cols["item_type"] == "function_call"
        assert cols["tool_name"] == "get_weather"
        assert cols["call_id"] == "c1"
        assert cols["openai_item_id"] == "fc1"
        assert cols["role"] is None

    def test_user_message_columns(self):
        cols = openai_columns({"role": "user", "content": "hi there"})
        assert cols["item_type"] == "message"
        assert cols["role"] == "user"
        assert cols["text_content"] == "hi there"

    def test_text_from_output_parts(self):
        item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hello"}]}
        assert openai_text(item) == "hello"

    def test_text_from_function_output(self):
        assert openai_text({"type": "function_call_output", "output": "22C"}) == "22C"


class TestClaudeExtraction:
    def test_text_skips_thinking_blocks(self):
        raw = {"content": [{"thinking": "...", "signature": "x"}, {"text": "the answer"}]}
        assert claude_text(raw) == "the answer"

    def test_text_from_result(self):
        assert claude_text({"subtype": "success", "result": "done"}) == "done"

    def test_as_uuid(self):
        val = "1ec26928-c713-485c-9b48-d1601230d2c5"
        assert isinstance(_as_uuid(val), uuid.UUID)
        assert _as_uuid(None) is None
        assert _as_uuid("not-a-uuid") is None


class TestPydanticExtraction:
    def test_text_from_request(self):
        assert pydantic_text({"parts": [{"part_kind": "user-prompt", "content": "weather?"}]}) == "weather?"

    def test_text_from_response(self):
        assert pydantic_text({"parts": [{"part_kind": "text", "content": "18C sunny"}]}) == "18C sunny"

    def test_text_from_list_content_keeps_only_strings(self):
        payload = {"parts": [{"part_kind": "user-prompt", "content": ["describe", {"kind": "binary"}]}]}
        assert pydantic_text(payload) == "describe"
