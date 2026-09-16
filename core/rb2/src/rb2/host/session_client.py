"""The runtime's side of the capability: typed calls, and no way to name anything else.

This is what a dispatched agent runtime holds instead of a database. Its methods are
:class:`~rb2.host.session.ConversationSession`'s, argument for argument, and its constructors
are the two transports of ADR 0127 §3 — so the *shape* of the boundary is the same whether the
runtime is a pooled worker on the host's own machine or a container on another node.

Three things are absent on purpose, and they are the client's contribution to the security
argument rather than omissions to fill in later:

* **No scope arguments.** There is no ``tenant=``, no ``conversation_id=``, no ``run_id=`` on any
  method. A runtime cannot express a request for another conversation, so a runtime that has been
  talked into trying — by a prompt, a tool result, a malicious attachment — has nothing to send.
* **No base-URL freedom after construction, and no plaintext by accident.**
  :meth:`ConversationSessionClient.over_network` refuses an ``http://`` URL unless the caller
  spells out ``allow_plaintext``, because a capability is a bearer token and a client that
  silently downgrades is the same leak as a server that silently accepts.
* **No credential but the capability.** The client holds a token the host minted for one run. It
  holds no DSN, no key and no project token, and there is no method that would return one.

Refusals arrive as codes and are re-raised as the classes in :mod:`rb2.host.errors`, so a
runtime writes ``except StaleGeneration`` — the answer agent-image v2 requires it to exit on —
rather than matching a string.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import TracebackType
from typing import Any

import httpx

from rb2.history.host_schema import derive_commit_id, payload_digest

from .capability import BEARER
from .errors import BY_CODE, SessionError
from .session import CommitOutcome, Continuation, FileBytes, HistoryPage, MemoryView
from .session_transport import PREFIX

#: How long a single operation may take before the client gives up. Generous for a file body,
#: short enough that a wedged host does not become a wedged turn.
DEFAULT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class FileDownload:
    """An attachment being read from the host: what it is, and the bytes, still on the wire.

    Handed out by :meth:`ConversationSessionClient.files_open` and valid only inside that context
    manager — past it the response is closed, which is the point: a download that outlived its
    request would be a runtime holding a file handle to the host.
    """

    ref: str
    media_type: str
    byte_size: int
    _response: httpx.Response

    def chunks(self) -> AsyncIterator[bytes]:
        """The file's bytes as they arrive."""
        return self._response.aiter_bytes()


class ConversationSessionClient:
    """A capability, as the runtime calls it. Async, because a runtime's turn loop is.

    Construct through :meth:`over_unix_socket` or :meth:`over_network`; the initializer takes an
    already-configured :class:`httpx.AsyncClient` so a test (and an in-process host) can hand it
    an ASGI transport instead of a real connection.
    """

    def __init__(self, http: httpx.AsyncClient, token: str, *, prefix: str = PREFIX) -> None:
        self._http = http
        self._token = token
        self._prefix = prefix.rstrip("/")

    # -- construction ------------------------------------------------------------------------

    @classmethod
    def over_unix_socket(
        cls,
        path: str,
        token: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        prefix: str = PREFIX,
    ) -> ConversationSessionClient:
        """A local runtime's client. The URL's host is a placeholder — the socket path is the
        address, and nothing resolvable appears anywhere, so this client cannot be pointed at a
        network endpoint by a DNS answer."""
        transport = httpx.AsyncHTTPTransport(uds=path)
        http = httpx.AsyncClient(transport=transport, base_url="http://ragbits-host", timeout=timeout)
        return cls(http, token, prefix=prefix)

    @classmethod
    def over_network(
        cls,
        base_url: str,
        token: str,
        *,
        verify: Any = True,
        cert: Any = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        allow_plaintext: bool = False,
        prefix: str = PREFIX,
    ) -> ConversationSessionClient:
        """A remote runtime's client over TLS.

        ``verify`` and ``cert`` are httpx's: a deployment pinning its own CA passes the bundle,
        and one running mutual TLS — the stronger of the two authenticated transports the ADR
        allows — passes the client certificate here. Certificate verification is never disabled by
        this constructor; a caller that wants that passes ``verify=False`` itself and owns it.
        """
        if not allow_plaintext and not base_url.lower().startswith("https://"):
            raise ValueError(
                "a conversation capability may not be sent over a plaintext network transport; "
                "use https:// (or a Unix socket for a local runtime)"
            )
        http = httpx.AsyncClient(base_url=base_url, verify=verify, cert=cert, timeout=timeout)
        return cls(http, token, prefix=prefix)

    @classmethod
    def over_asgi(cls, app: Any, token: str, *, prefix: str = PREFIX) -> ConversationSessionClient:
        """The same client against an in-process ASGI app — what a single-process development
        host and this package's tests use, so the surface under test is the real one."""
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ragbits-host")
        return cls(http, token, prefix=prefix)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> ConversationSessionClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    # -- the operations ----------------------------------------------------------------------

    async def history(self, *, after_seq: int | None = None, limit: int | None = None) -> HistoryPage:
        return HistoryPage.from_wire(await self._json("history", {"after_seq": after_seq, "limit": limit}))

    async def pages(self, *, limit: int | None = None):
        """Every page of the event log, in order — the loop a runtime would otherwise write.

        Paging, not one big read: the surface is bounded on purpose (ADR 0127 §3), and a helper
        that hides the bound would put the whole log back in one response.
        """
        cursor: int | None = None
        while True:
            page = await self.history(after_seq=cursor, limit=limit)
            yield page
            if page.exhausted:
                return
            cursor = page.cursor

    async def continuation(self) -> Continuation:
        return Continuation.from_wire(await self._json("continuation", {}))

    async def memory(self) -> MemoryView:
        return MemoryView.from_wire(await self._json("memory", {}))

    async def commit_status(self, commit_id: str) -> CommitOutcome:
        """The durable outcome of a commit — what a runtime calls **before** retrying anything
        after a lost acknowledgement (ADR 0127 §4 step 6). ``unknown`` is the only status that
        warrants a retry, and the retry uses the same ``commit_id``."""
        return CommitOutcome.from_wire(await self._json("commit_status", {"commit_id": commit_id}))

    async def commit(self, record: dict, *, commit_id: str | None = None) -> CommitOutcome:
        """Hand the prepared record to the host. Idempotent under the same
        ``(run, commit_id)``: a repeat is answered from the record and writes nothing."""
        body = {"record": record, "commit_id": commit_id}
        return CommitOutcome.from_wire(await self._json("commit", body))

    async def checkpoint(self, entries: list) -> int:
        return int((await self._json("checkpoint", {"entries": entries}))["staged"])

    async def checkpoint_load(self, kind: str, key: dict | None = None) -> list:
        """This run's view of an SDK checkpoint stream — committed state plus its own staged tail.

        What :class:`~rb2.core.session_store.CheckpointSessionStore` calls for
        ``SessionStore.load``; a resume of a *later* run sees only the committed part, because the
        fence is the run's.
        """
        return list((await self._json("checkpoint.load", {"kind": kind, "key": key}))["entries"])

    async def checkpoint_subkeys(self, kind: str, key: dict | None = None) -> list[str]:
        """The stream's subagent subkeys, committed and staged — ``SessionStore.list_subkeys``."""
        return list((await self._json("checkpoint.subkeys", {"kind": kind, "key": key}))["subkeys"])

    async def emit(self, event: dict) -> None:
        await self._json("emit", {"event": event})

    @asynccontextmanager
    async def files_open(self, ref: str) -> AsyncIterator[FileDownload]:
        """An authorized attachment, streamed — the form a runtime should reach for.

        Used as a context manager so the response stays open exactly as long as the caller is
        reading it::

            async with session.files_open(ref) as download:
                async for chunk in download.chunks():
                    sink.write(chunk)

        The bytes never become one object in the runtime's memory unless the runtime asks for
        that (:meth:`files_get`), and nothing of the file is durable on the runtime's side: the
        next turn — on a *replacement* runtime, on another node — opens it again from the host.
        """
        request = self._http.build_request(
            "POST",
            f"{self._prefix}/files.get",
            json={"ref": ref},
            headers={"authorization": f"{BEARER}{self._token}"},
        )
        response = await self._http.send(request, stream=True)
        try:
            if response.status_code >= 400:
                await response.aread()
                raise _refusal(response)
            yield FileDownload(
                ref=response.headers.get("x-ragbits-blob-ref", ref),
                media_type=response.headers.get("content-type", "application/octet-stream"),
                byte_size=int(response.headers.get("content-length") or 0),
                _response=response,
            )
        finally:
            await response.aclose()

    async def files_get(self, ref: str) -> FileBytes:
        """The same attachment, materialised, for a caller that wants it in one piece."""
        async with self.files_open(ref) as download:
            data = b"".join([chunk async for chunk in download.chunks()])
            return FileBytes(ref=download.ref, media_type=download.media_type, data=data)

    async def files_put(self, data: bytes, media_type: str = "application/octet-stream") -> str:
        response = await self._post("files.put", content=data, headers={"content-type": media_type})
        return str(response.json()["ref"])

    async def files_put_stream(
        self, chunks: Iterable[bytes] | AsyncIterable[bytes], media_type: str = "application/octet-stream"
    ) -> str:
        """Upload a file the runtime is producing as it produces it.

        httpx sends an iterable body chunked, so a generated artifact never has to exist whole on
        the runtime's side either — which is what "no runtime-local durable bytes" means in the
        direction that writes.
        """
        response = await self._post("files.put", content=chunks, headers={"content-type": media_type})
        return str(response.json()["ref"])

    async def files_reference(self, ref: str) -> str:
        return str((await self._json("files.reference", {"ref": ref}))["ref"])

    # -- lost-response recovery ----------------------------------------------------------------

    @staticmethod
    def commit_id_for(run_id: str, record: dict) -> str:
        """The id this record would commit under, derived locally.

        Lets a runtime that lost its acknowledgement — and with it the id it was told — ask
        :meth:`commit_status` about the record it still holds, without having had to persist
        anything of its own. Same derivation as the host's, by importing the host's.
        """
        return derive_commit_id(run_id, payload_digest(record))

    # -- internals ------------------------------------------------------------------------------

    async def _json(self, operation: str, body: dict) -> dict:
        response = await self._post(operation, json={k: v for k, v in body.items() if v is not None})
        return response.json()

    async def _post(self, operation: str, **kwargs: Any) -> httpx.Response:
        headers = {**kwargs.pop("headers", {}), "authorization": f"{BEARER}{self._token}"}
        response = await self._http.post(f"{self._prefix}/{operation}", headers=headers, **kwargs)
        if response.status_code >= 400:
            raise _refusal(response)
        return response


def _refusal(response: httpx.Response) -> SessionError:
    """A wire refusal as the class that names it.

    An unrecognised code becomes the base :class:`SessionError` rather than an assertion: a host
    ahead of this client refuses for reasons this client has no word for yet, and the correct
    behaviour then is to fail the operation, not to crash the runtime on an unknown string.
    """
    try:
        payload = response.json()
        error = payload["error"]
        code, message = error["code"], error.get("message", "")
    except (ValueError, KeyError, TypeError):
        return SessionError(f"the host refused the operation ({response.status_code})")
    return BY_CODE.get(code, SessionError)(message or None)
