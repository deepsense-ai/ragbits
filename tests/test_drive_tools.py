"""``examples/_shared/drive_tools.py``: GoogleDriveTools degrades gracefully, builds a valid
multipart upload, and is servable as a connection tool class on every adapter.

Imported the way ``test_calendar_tools.py`` and ``test_gmail_tools.py`` import their subjects:
``examples/_shared`` onto ``sys.path`` first, because these standalone tool classes are shared by
the travel examples rather than packaged in the workspace.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
import respx
from rb2.core.artifacts import ArtifactSink, reset_artifact_sink, set_artifact_sink
from rb2.core.tools import bind, describe_tools, validation_errors

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples" / "_shared"))

# ty can't statically follow the sys.path.insert above (it's a runtime-only mechanism for
# importing this standalone example module, not a workspace package) — the tests below prove the
# import resolves correctly at runtime.
from drive_tools import GoogleDriveTools  # noqa: E402  # ty: ignore[unresolved-import]

FILES = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"

REAUTH = "Google Drive access has expired or was revoked — reconnect it in the widget and try again."
UNREACHABLE = "Could not reach Google Drive — please try again."
NOT_OURS = (
    "That document is missing or is not accessible to this application. "
    "The Drive connection grants app-level file access, not access to the whole Drive."
)


@pytest.fixture
def tools() -> GoogleDriveTools:
    return GoogleDriveTools(access_token="tok123")


def _parts(request: httpx.Request) -> tuple[dict, str]:
    """The (metadata, content) halves of a multipart/related upload body, as sent on the wire."""
    body = request.content.decode("utf-8")
    boundary = request.headers["Content-Type"].split("boundary=")[1]
    chunks = [chunk for chunk in body.split(f"--{boundary}") if chunk.strip() and chunk.strip() != "--"]
    metadata = json.loads(chunks[0].split("\r\n\r\n", 1)[1].strip())
    content = chunks[1].split("\r\n\r\n", 1)[1]
    return metadata, content.rstrip("\r\n")


# --- the class is servable at all ----------------------------------------------------------------


def test_drive_tools_passes_boot_validation():
    """What ``app.use(conns)`` runs at startup — an unserveable signature fails the server start
    rather than a user's first turn."""
    assert validation_errors({"google-drive": GoogleDriveTools}) == []


def test_every_public_async_method_is_exposed_as_a_qualified_tool():
    names = {tool.name for tool in describe_tools(GoogleDriveTools, "google-drive")}
    assert names == {
        "google-drive__save_trip_document",
        "google-drive__deliver_trip_document",
        "google-drive__list_trip_documents",
        "google-drive__read_trip_document",
        "google-drive__update_trip_document",
    }


def test_the_three_connections_tool_names_do_not_collide():
    """The qualifier is what keeps three Google connections apart. Worth asserting rather than
    assuming: ``validation_errors`` checks it across a *set* of classes, which is the shape the
    app actually registers."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "examples" / "_shared"))
    from calendar_tools import GoogleCalendarTools  # ty: ignore[unresolved-import]
    from gmail_tools import GmailTools  # ty: ignore[unresolved-import]

    assert (
        validation_errors(
            {
                "google-calendar": GoogleCalendarTools,
                "google-gmail": GmailTools,
                "google-drive": GoogleDriveTools,
            }
        )
        == []
    )


# --- save_trip_document ---------------------------------------------------------------------------


async def test_save_posts_a_well_formed_multipart_upload(tools):
    """Drive converts an uploaded text/plain body into a real Google Doc only when the metadata part
    asks for it — so both halves of the multipart body have to be right."""
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.post(url__startswith=UPLOAD).mock(
            return_value=httpx.Response(
                200, json={"id": "f1", "name": "Lisbon", "webViewLink": "https://docs.google.com/d/f1"}
            )
        )
        result = await tools.save_trip_document(name="Lisbon", content="Day 1: arrive.")

    request = route.calls[0].request
    assert request.url.params["uploadType"] == "multipart"
    assert request.headers["Content-Type"].startswith("multipart/related; boundary=")
    metadata, content = _parts(request)
    assert metadata == {"name": "Lisbon", "mimeType": "application/vnd.google-apps.document"}
    assert content == "Day 1: arrive."
    assert "f1" in result
    assert "https://docs.google.com/d/f1" in result


async def test_save_sends_utf8_content_intact(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.post(url__startswith=UPLOAD).mock(return_value=httpx.Response(200, json={"id": "f1"}))
        await tools.save_trip_document(name="Plan", content="Zbiórka na Świętokrzyskiej")
    _, content = _parts(route.calls[0].request)
    assert content == "Zbiórka na Świętokrzyskiej"


async def test_save_refuses_content_that_would_truncate_the_upload(tools):
    """Content containing the boundary line would end the multipart body early and silently save a
    partial document. Refusing beats saving half an itinerary."""
    with respx.mock(assert_all_called=False) as respx_mock:
        route = respx_mock.post(url__startswith=UPLOAD)
        result = await tools.save_trip_document(name="Plan", content="x\n--ragbits-drive-boundary-8f2c1a\ny")
    assert not route.called
    assert "could not be uploaded" in result


async def test_save_401_asks_the_user_to_reconnect(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(url__startswith=UPLOAD).mock(return_value=httpx.Response(401))
        result = await tools.save_trip_document(name="Plan", content="…")
    assert result == REAUTH


async def test_save_network_failure_returns_graceful_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(url__startswith=UPLOAD).mock(side_effect=httpx.ConnectError("boom"))
        result = await tools.save_trip_document(name="Plan", content="…")
    assert result == UNREACHABLE


# --- list_trip_documents --------------------------------------------------------------------------


async def test_list_returns_rows_newest_first(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.get(FILES).mock(
            return_value=httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "f1",
                            "name": "Lisbon",
                            "modifiedTime": "2026-09-01T10:00:00Z",
                            "webViewLink": "https://docs.google.com/d/f1",
                        }
                    ]
                },
            )
        )
        result = await tools.list_trip_documents()

    params = route.calls[0].request.url.params
    assert params["orderBy"] == "modifiedTime desc"
    assert params["q"] == "trashed = false"
    assert result == [
        {
            "id": "f1",
            "name": "Lisbon",
            "modified": "2026-09-01T10:00:00Z",
            "link": "https://docs.google.com/d/f1",
        }
    ]


async def test_list_with_nothing_saved_returns_an_empty_list(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(FILES).mock(return_value=httpx.Response(200, json={}))
        assert await tools.list_trip_documents() == []


async def test_list_clamps_an_oversized_max_results(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.get(FILES).mock(return_value=httpx.Response(200, json={"files": []}))
        await tools.list_trip_documents(max_results=500)
    assert route.calls[0].request.url.params["pageSize"] == "25"


async def test_list_network_failure_returns_a_single_error_row(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(FILES).mock(side_effect=httpx.TimeoutException("boom"))
        assert await tools.list_trip_documents() == [{"error": UNREACHABLE}]


# --- read_trip_document ---------------------------------------------------------------------------


async def test_read_exports_the_document_as_plain_text(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, text="Day 1: arrive."))
        result = await tools.read_trip_document(file_id="f1")
    assert route.calls[0].request.url.params["mimeType"] == "text/plain"
    assert result == "Day 1: arrive."


async def test_read_truncates_a_very_long_document(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, text="x" * 20_000))
        result = await tools.read_trip_document(file_id="f1")
    assert "truncated" in result
    assert len(result) < 9_000


async def test_read_reports_an_empty_document_as_empty(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, text="   \n"))
        assert await tools.read_trip_document(file_id="f1") == "That document is empty."


async def test_read_404_explains_the_drive_file_scope_rather_than_saying_reconnect(tools):
    """Under `drive.file` a file the app did not create is simply invisible. Telling the user to
    reconnect would send them round a loop that cannot possibly help."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(404))
        assert await tools.read_trip_document(file_id="f1") == NOT_OURS


async def test_read_403_gets_the_same_explanation_as_404(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(403))
        assert await tools.read_trip_document(file_id="f1") == NOT_OURS


async def test_read_quotes_the_file_id_in_the_path(tools):
    """A hallucinated id containing a '/' must not reshape the request path."""
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.get(url__regex=rf"{FILES}/.*/export").mock(return_value=httpx.Response(200, text="hi"))
        await tools.read_trip_document(file_id="weird/id")
    assert route.calls[0].request.url.raw_path.decode().startswith("/drive/v3/files/weird%2Fid/export")


# --- update_trip_document -------------------------------------------------------------------------


async def test_update_sends_the_new_body_as_plain_text_media(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        route = respx_mock.patch(url__startswith=f"{UPLOAD}/f1").mock(
            return_value=httpx.Response(200, json={"id": "f1"})
        )
        result = await tools.update_trip_document(file_id="f1", content="Day 1: revised.")

    request = route.calls[0].request
    assert request.url.params["uploadType"] == "media"
    assert request.headers["Content-Type"] == "text/plain; charset=UTF-8"
    assert request.content.decode() == "Day 1: revised."
    assert "f1" in result


async def test_update_404_explains_the_drive_file_scope(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.patch(url__startswith=f"{UPLOAD}/f1").mock(return_value=httpx.Response(404))
        assert await tools.update_trip_document(file_id="f1", content="…") == NOT_OURS


async def test_update_network_failure_returns_graceful_message(tools):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.patch(url__startswith=f"{UPLOAD}/f1").mock(side_effect=httpx.ConnectError("boom"))
        assert await tools.update_trip_document(file_id="f1", content="…") == UNREACHABLE


# --- deliver_trip_document: the artifact path -------------------------------------------------------
#
# The whole point of this tool is a negative: the document's bytes reach the *user* without reaching
# the model's context. Every test below asserts both halves of that.


@pytest.fixture
def sink():
    """A turn's artifact sink, installed the way every adapter installs one around a run."""
    collected = ArtifactSink()
    token = set_artifact_sink(collected)
    try:
        yield collected
    finally:
        reset_artifact_sink(token)


async def test_deliver_emits_the_bytes_as_an_artifact_and_never_returns_them(tools, sink):
    pdf = b"%PDF-1.7 ... itinerary bytes ..."
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1").mock(return_value=httpx.Response(200, json={"name": "Lisbon itinerary"}))
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, content=pdf))
        result = await tools.deliver_trip_document(file_id="f1")

    # Reached the user: one artifact, correctly named and typed.
    assert len(sink.items) == 1
    assert sink.items[0].name == "Lisbon itinerary.pdf"
    assert sink.items[0].mime_type == "application/pdf"
    assert sink.items[0].data == pdf

    # Did NOT reach the model: the return value carries a confirmation, not the document.
    assert "itinerary bytes" not in result
    assert pdf.decode("latin-1") not in result
    assert "Lisbon itinerary" in result
    assert len(result) < 200


async def test_deliver_asks_drive_for_the_requested_export_format(tools, sink):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1").mock(return_value=httpx.Response(200, json={"name": "Plan"}))
        route = respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, content=b"PK\x03\x04"))
        await tools.deliver_trip_document(file_id="f1", file_format="docx")

    expected = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert route.calls[0].request.url.params["mimeType"] == expected
    assert sink.items[0].name == "Plan.docx"
    assert sink.items[0].mime_type == expected


async def test_deliver_rejects_an_unknown_format_without_calling_drive(tools, sink):
    """The Literal annotation puts an enum in the schema; it does not validate the call. A model
    that sends "epub" anyway gets a sentence back, not an exception and not a 400 from Google."""
    with respx.mock(assert_all_called=False) as respx_mock:
        export = respx_mock.get(f"{FILES}/f1/export")
        result = await tools.deliver_trip_document(file_id="f1", file_format="epub")
    assert not export.called
    assert sink.items == []
    assert "Unsupported format" in result


async def test_deliver_falls_back_to_a_generic_name_when_the_title_cannot_be_read(tools, sink):
    """A failed metadata lookup must not cost the delivery — a card called "document" still works."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1").mock(return_value=httpx.Response(500))
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, content=b"text"))
        await tools.deliver_trip_document(file_id="f1", file_format="txt")
    assert sink.items[0].name == "document.txt"


async def test_deliver_sanitizes_a_title_that_would_escape_the_filename(tools, sink):
    """The title is model- or user-supplied and ends up in a Content-Disposition header."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1").mock(return_value=httpx.Response(200, json={"name": "../../etc/passwd"}))
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, content=b"x"))
        await tools.deliver_trip_document(file_id="f1", file_format="txt")
    name = sink.items[0].name
    assert "/" not in name and "\\" not in name  # no path separators survive
    assert not name.startswith(".")  # and it cannot start a traversal or hide as a dotfile
    assert name.endswith(".txt")


async def test_deliver_refuses_an_oversized_export_rather_than_buffering_it(tools, sink):
    """Artifact bytes sit in the turn's sink until the run finishes, so the cap is a memory bound."""
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1").mock(return_value=httpx.Response(200, json={"name": "Huge"}))
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, content=b"x" * (11 * 1024 * 1024)))
        result = await tools.deliver_trip_document(file_id="f1")
    assert sink.items == []
    assert "too large" in result
    assert "Drive link" in result


async def test_deliver_404_explains_the_drive_file_scope_and_emits_nothing(tools, sink):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1").mock(return_value=httpx.Response(404))
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(404))
        result = await tools.deliver_trip_document(file_id="f1")
    assert sink.items == []
    assert result == NOT_OURS


async def test_deliver_network_failure_emits_nothing(tools, sink):
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1").mock(return_value=httpx.Response(200, json={"name": "Plan"}))
        respx_mock.get(f"{FILES}/f1/export").mock(side_effect=httpx.ConnectError("boom"))
        result = await tools.deliver_trip_document(file_id="f1")
    assert sink.items == []
    assert result == UNREACHABLE


async def test_delivery_survives_the_bound_handler_the_capability_path_actually_calls(tools, sink):
    """The proof that matters: not the method called directly, but the ``ToolSpec.handler`` the
    adapters invoke — ``describe_tools`` + ``bind``, exactly as ``resolve_connected_tools`` builds
    it. ``bind`` wraps the coroutine in ``guarded`` without spawning a task or a thread, so the
    turn's artifact sink (a ContextVar) is still the one in scope when the tool runs. If that ever
    stopped being true, delivery would silently emit into nothing and this test is what would say so.
    """
    spec = next(
        bind(tool, tools)
        for tool in describe_tools(GoogleDriveTools, "google-drive")
        if tool.method_name == "deliver_trip_document"
    )
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.get(f"{FILES}/f1").mock(return_value=httpx.Response(200, json={"name": "Lisbon"}))
        respx_mock.get(f"{FILES}/f1/export").mock(return_value=httpx.Response(200, content=b"%PDF-1.7 secret"))
        result = await spec.handler(file_id="f1")

    assert [item.name for item in sink.items] == ["Lisbon.pdf"]
    assert sink.items[0].data == b"%PDF-1.7 secret"
    assert "secret" not in result
