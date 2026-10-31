"""The document source helper preserves the wire locator and assistant message association."""

import pytest
from rb2 import document_source_event
from rb2.core.events import event_to_wire


def test_document_source_wire():
    event = document_source_event("handbook", "answer-1", "Employee handbook", metadata={"page": 12})
    assert event_to_wire(event) == {
        "type": "CUSTOM",
        "name": "ragbits.document_source",
        "value": {"id": "handbook", "messageId": "answer-1", "title": "Employee handbook", "metadata": {"page": 12}},
    }


@pytest.mark.parametrize("args", [("", "a1", "Title"), ("d1", " ", "Title"), ("d1", "a1", "")])
def test_document_source_requires_a_locator_and_title(args):
    with pytest.raises(ValueError, match="must be a non-empty string"):
        document_source_event(*args)
