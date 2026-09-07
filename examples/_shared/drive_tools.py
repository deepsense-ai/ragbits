"""Google Drive tools, gated behind the ``google-drive`` connection.

The third sibling of ``calendar_tools.py`` and ``gmail_tools.py``, written to the same contract:
a plain class with no agent-SDK import, one credential in the constructor, every public async
method a tool. Registered in a ``server.py`` with ``conns.tools("google-drive")(GoogleDriveTools)``,
resolved per turn by ``rb2.connections.resolve_connected_tools``, and — like its siblings — a
separate connection sharing the one Google OAuth2 client rather than extra scopes bolted onto an
existing one (see ``gmail_tools.py``'s docstring for why that distinction matters).

**Scoped to ``drive.file``, which is narrower than it first looks and deliberately so.** That scope
grants access to files created by or explicitly opened/shared with this application, not the whole
Drive. It is app-level access, not a boundary between conversations. Two
consequences worth stating plainly, because the second is the kind of thing a model will otherwise
promise a user:

- It is a **non-sensitive** scope at Google. Unlike the Gmail scopes next door, it needs no app
  verification, so this connection works for outside users on an unverified deployment. Least
  privilege is not only the safe default here, it is the cheap one.
- This example has no picker for granting access to existing files. ``list_trip_documents`` lists
  files available to this OAuth app, potentially including files from other conversations.
  Reading a user's whole Drive means ``drive.readonly`` — a
  restricted scope with the verification burden that implies, and a much larger thing to ask a user
  to consent to for a travel assistant.

Documents are created as real Google Docs (``application/vnd.google-apps.document``) rather than
plain-text blobs: Drive converts an uploaded ``text/plain`` body on the way in, so the user opens an
itinerary in Docs and can edit it, and the round trip back out is an export.

**Getting a document back out has two paths, and which one the model picks matters.** "What does it
say?" and "give me that document" are different requests, and answering both by pulling the text
into the model's context makes the second one needlessly expensive — a tool result joins
``agent_history``, so it is replayed on *every* later turn of the conversation, not paid for once:

- :meth:`GoogleDriveTools.read_trip_document` pulls the text in, for when the model has to reason
  over it — answer a question, extract a detail, revise it. That is what the context is for.
- :meth:`GoogleDriveTools.deliver_trip_document` exports the file and hands it straight to the user
  as a download card via :func:`rb2.emit_artifact`, and returns the model nothing but a one-line
  confirmation. The bytes go to the tenant blob store and stream as a ``ragbits.artifact`` event; they
  never enter the context, so delivering a 40-page PDF costs about as much as delivering a haiku.

The docstrings below are what steers that choice — they are the instruction the model actually
reads at the moment it decides — which is why each says plainly when *not* to call it.

Talks to the Drive v3 REST API with plain ``httpx``, like its siblings, so no
``google-api-python-client`` dependency is needed.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal
from urllib.parse import quote

import httpx

# The host framework, not an agent SDK — the distinction its siblings' "imports no SDK" note is
# really about. A connection tool class is instantiated only by `resolve_connected_tools`, inside a
# served turn, so `ragbits` is present by construction and the turn's artifact sink is always
# installed (every adapter sets one around the run, so this works on all four, not just Pydantic AI).
from rb2 import emit_artifact

logger = logging.getLogger(__name__)

#: Metadata, listing and export live on the ordinary API host; anything carrying a file *body* goes
#: to the upload host. Two constants rather than one base plus a flag, because which host a call
#: belongs to is a fact about the call, not a mode.
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"

#: Drive converts an uploaded text/plain body into a real Google Doc when the metadata asks for
#: this mime type — which is what makes a saved itinerary something the user can open and edit.
_GOOGLE_DOC = "application/vnd.google-apps.document"

_REAUTH_HINT = "Google Drive access has expired or was revoked — reconnect it in the widget and try again."
_UNREACHABLE_HINT = "Could not reach Google Drive — please try again."
_NOT_OURS_HINT = (
    "That document is missing or is not accessible to this application. "
    "The Drive connection grants app-level file access, not access to the whole Drive."
)

#: Cap on a listing, for the reason `search_emails` caps its own: a model asked for "my documents"
#: will happily ask for hundreds, and every row costs context.
_MAX_RESULTS = 25

#: Truncation point for an exported document handed back **to the model**. Only bounds the
#: reasoning path (`read_trip_document`); a delivered artifact is never truncated, because nothing
#: about it costs context.
_MAX_CONTENT_CHARS = 8000

#: What `deliver_trip_document`'s `file_format` accepts, and the Drive export mime type each means.
#: Keys are the enum the model sees (a `Literal`, so the schema carries the options); values are
#: long-established Google Docs export types.
_EXPORT_FORMATS = {
    "pdf": ("application/pdf", "pdf"),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"),
    "txt": ("text/plain", "txt"),
}

#: Refuse to buffer more than this into an artifact. The bytes are held in memory in the turn's sink
#: until the run finishes, so an unbounded export is an unbounded allocation per turn.
_MAX_ARTIFACT_BYTES = 10 * 1024 * 1024

#: Fixed boundary for the multipart/related create. Safe because the parts are ours: the metadata is
#: JSON we serialize and the body is text we send verbatim — and a body that happened to contain
#: this line would break the upload, which is why `_multipart_body` refuses that case outright.
_BOUNDARY = "ragbits-drive-boundary-8f2c1a"


class GoogleDriveTools:
    """Save, list, read, and update trip documents in the connected user's Google Drive."""

    def __init__(self, access_token: str) -> None:
        self._token = access_token

    async def save_trip_document(self, name: str, content: str) -> str:
        """Save a trip document (itinerary, packing list, budget) to the user's Google Drive.

        Creates a new Google Doc the user can open and edit. Use ``update_trip_document`` to
        revise one that already exists rather than saving a second copy.

        Args:
            name: The document's title, e.g. "Lisbon trip — itinerary".
            content: The document's full text content.
        """
        body = _multipart_body({"name": name, "mimeType": _GOOGLE_DOC}, content)
        if body is None:
            return (
                "That content could not be uploaded because of an internal formatting conflict — "
                "rephrase it slightly and try again."
            )
        response = await self._request(
            "POST",
            f"{DRIVE_UPLOAD_API}/files?uploadType=multipart&fields=id,name,webViewLink",
            content=body,
            headers={"Content-Type": f"multipart/related; boundary={_BOUNDARY}"},
        )
        if _failed(response):
            return self._failure(response, "save the document")
        created = response.json()
        link = created.get("webViewLink", "")
        return f"Saved {created.get('name', name)!r} to Google Drive (id: {created.get('id')}). {link}".strip()

    async def list_trip_documents(self, max_results: int = 10) -> list[dict]:
        """List the trip documents this assistant has saved to the user's Drive, newest first.

        Titles, timestamps and links only — no document contents, so this is the cheap way to find
        the document the user means. Identify it from here, then either deliver it
        (``deliver_trip_document``) or read it (``read_trip_document``) depending on what was asked.

        This sees documents available to this OAuth application, including other conversations'
        documents, not the whole Drive. An empty result does not mean the user's Drive is empty.

        Args:
            max_results: How many documents to return, 1-25. Defaults to 10.

        Returns a list of ``{id, name, modified, link}`` dicts, or a single ``{"error": ...}`` entry
        if Drive could not be read.
        """
        wanted = max(1, min(int(max_results or 1), _MAX_RESULTS))
        params = {
            "q": "trashed = false",
            "orderBy": "modifiedTime desc",
            "pageSize": wanted,
            "fields": "files(id,name,modifiedTime,webViewLink)",
        }
        response = await self._request("GET", f"{DRIVE_API}/files", params=params)
        if _failed(response):
            return [{"error": self._failure(response, "list Drive documents")}]
        return [
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "modified": item.get("modifiedTime"),
                "link": item.get("webViewLink"),
            }
            for item in response.json().get("files", [])
        ]

    async def read_trip_document(self, file_id: str) -> str:
        """Read a saved document's text into context, to answer a question about it or revise it.

        Call this **only when you need the words to do the work** — the user asked what the document
        says, wants a detail out of it, or wants it rewritten (read first, then
        ``update_trip_document``).

        Do **not** call it just to hand the document over. If the user only wants the document
        itself, call ``deliver_trip_document`` instead, or give them the link from
        ``list_trip_documents`` — both cost nothing, while reading a long document occupies the
        conversation from here on.

        Args:
            file_id: The document id returned by ``save_trip_document`` or ``list_trip_documents``.
        """
        response = await self._request(
            "GET",
            f"{DRIVE_API}/files/{quote(file_id, safe='')}/export",
            params={"mimeType": "text/plain"},
        )
        if _failed(response):
            return self._failure(response, "read the document")
        content = response.text
        if not content.strip():
            return "That document is empty."
        if len(content) > _MAX_CONTENT_CHARS:
            return f"{content[:_MAX_CONTENT_CHARS]}\n\n[... truncated, document continues]"
        return content

    async def deliver_trip_document(self, file_id: str, file_format: Literal["pdf", "docx", "txt"] = "pdf") -> str:
        """Give a saved document to the user as a file they can download. Does not read it.

        This is the right tool whenever the user just wants the document — "send me the itinerary",
        "give me that as a PDF", "I want to print it". The file is exported from Drive and attached
        to your reply as a download card; you never see its contents, which is the point: handing
        over a document does not require knowing what is in it.

        After calling this, say in one sentence that the file is ready to download. Do not attempt
        to summarize or quote it — you do not have it, and the user already does.

        Args:
            file_id: The document id returned by ``save_trip_document`` or ``list_trip_documents``.
            file_format: One of "pdf" (default, best for reading and printing), "docx" (editable in
                Word), or "txt" (plain text).
        """
        # The annotation puts an enum in the schema the model is shown; it does not *validate* the
        # call — the handler receives whatever JSON arrived. Same lesson the ragbits example's
        # `update_plan` records: check, and hand a wrong value back as text rather than raising.
        chosen = _EXPORT_FORMATS.get(str(file_format).strip().lower())
        if chosen is None:
            return f"Unsupported format {file_format!r} — ask for one of: {', '.join(_EXPORT_FORMATS)}."
        mime_type, extension = chosen

        # The document's own title, so the download card is named the way the user knows it. One
        # cheap metadata call — and a failure here is not worth refusing the delivery over.
        name = await self._document_name(file_id)

        response = await self._request(
            "GET",
            f"{DRIVE_API}/files/{quote(file_id, safe='')}/export",
            params={"mimeType": mime_type},
        )
        if _failed(response):
            return self._failure(response, "deliver the document")
        data = response.content
        if len(data) > _MAX_ARTIFACT_BYTES:
            return (
                f"That document exports to {len(data) // 1024 // 1024} MB, which is too large to "
                "attach. Offer the user its Drive link instead."
            )

        # The whole point of this tool: the bytes go to the turn's artifact sink — persisted to the
        # blob store and streamed as a `ragbits.artifact` download card — and what comes back into the
        # model's context is the sentence below, not the document.
        emit_artifact(f"{name}.{extension}", data, mime_type)
        return (
            f"Delivered {name!r} to the user as a downloadable {file_format.lower()} file "
            f"({len(data)} bytes). You have not read its contents and do not need to."
        )

    async def update_trip_document(self, file_id: str, content: str) -> str:
        """Replace the entire text of a trip document this assistant saved earlier.

        This overwrites the document rather than appending — read it first if the new version has
        to build on the old one.

        Args:
            file_id: The document id returned by ``save_trip_document`` or ``list_trip_documents``.
            content: The document's new full text content.
        """
        response = await self._request(
            "PATCH",
            f"{DRIVE_UPLOAD_API}/files/{quote(file_id, safe='')}?uploadType=media",
            content=content.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=UTF-8"},
        )
        if _failed(response):
            return self._failure(response, "update the document")
        return f"Updated the document (id: {file_id}). The previous contents were replaced."

    async def _document_name(self, file_id: str) -> str:
        """The document's title, for naming a delivered file. Falls back to a generic name rather
        than failing the delivery — a download card called "document" still works."""
        response = await self._request("GET", f"{DRIVE_API}/files/{quote(file_id, safe='')}", params={"fields": "name"})
        if _failed(response):
            return "document"
        return _safe_filename(response.json().get("name", "")) or "document"

    def _failure(self, response: httpx.Response | None, action: str) -> str:
        """The message to hand the model for a call :func:`_failed` has already rejected — the same
        three answers its siblings owe: reconnect, retry, or what Google actually said. A tool that
        raises instead kills the whole turn."""
        if response is None:
            return _UNREACHABLE_HINT
        if response.status_code == 401:  # noqa: PLR2004
            return _REAUTH_HINT
        if response.status_code in (403, 404):  # noqa: PLR2004
            # Under `drive.file` these two are the same situation wearing different hats: a file the
            # app did not create is invisible (404) or forbidden (403) depending on the endpoint, and
            # "reconnect" would be a dead end — no amount of re-consenting to this scope reveals it.
            return _NOT_OURS_HINT
        logger.error("Drive %s failed: HTTP %d — %s", action, response.status_code, response.text[:500])
        return f"Could not {action} (Google API returned {response.status_code})."

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response | None:
        """Issue one Drive API call; returns ``None`` (logged) on any network-level failure —
        callers treat that the same as a 4xx: a graceful message, never an uncaught exception that
        would fail the whole agent turn.

        Takes a full URL rather than a path, because Drive splits metadata and upload across two
        hosts and the caller is the one that knows which it means."""
        headers = {"Authorization": f"Bearer {self._token}", **kwargs.pop("headers", {})}
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                return await client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError:
            logger.exception("Drive API request failed: %s %s", method, url)
            return None


def _failed(response: httpx.Response | None) -> bool:
    """Whether a call needs :meth:`GoogleDriveTools._failure` to explain it — unreachable, or 4xx/5xx."""
    return response is None or response.status_code >= 400  # noqa: PLR2004


def _safe_filename(name: str) -> str:
    """A Drive title reduced to something safe to use as a downloaded file's name.

    The title is user (or model) supplied and ends up in a `Content-Disposition` header and on a
    filesystem, so path separators and control characters come out and the length is bounded.
    """
    cleaned = "".join(" " if character < " " else character for character in name)
    cleaned = cleaned.replace("/", "-").replace("\\", "-").strip(" .")
    return cleaned[:120]


def _multipart_body(metadata: dict, content: str) -> bytes | None:
    """One ``multipart/related`` upload body: JSON metadata, then the document text.

    ``None`` when ``content`` contains the boundary line, which would truncate the upload at that
    point and silently save a partial document. Refusing is the only honest answer available here —
    the caller turns it into a message the model can act on. Vanishingly unlikely, and cheaper to
    rule out than to debug.
    """
    delimiter = f"--{_BOUNDARY}"
    if delimiter in content:
        return None
    return (
        f"{delimiter}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"{delimiter}\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        f"{content}\r\n"
        f"{delimiter}--\r\n"
    ).encode()
