"""How a capability reaches the host: a Unix socket for local runtimes, authenticated TLS for
remote ones (ADR 0127 §3).

A ``ConversationSession`` capability is a bearer credential. Everything the boundary is worth
rests on it not being readable in transit and not being presentable by a process that should not
have it, so the transport is part of the design rather than a deployment detail:

* **Local runtimes** — a pooled worker or a per-conversation process on the host's own machine —
  reach the host over a **Unix domain socket**, whose access control is the filesystem's. The
  socket is created inside a directory the host owns, mode ``0700``, and the socket itself
  ``0660`` with an optional group: a process outside that group cannot ``connect()``, so it never
  gets far enough to present anything. No port is opened, so nothing on the network can reach the
  surface at all.
* **Remote runtimes** — a container on another host, another node in a cluster — reach it over an
  **encrypted, authenticated network transport**. This module refuses to serve a capability over
  a plaintext network hop: a bearer token in clear is a bearer token anyone on the path holds.

The host declares which it is bound to (:class:`Transport`), because it is the only party that
knows: an ASGI application cannot reliably tell a Unix socket from a loopback TCP connection, and
a guess that fails open would be the one bug that matters here. A host serving both mounts this
router twice, once per transport.

**One route, dispatched by operation name.** ``POST {PREFIX}/{operation}`` for every operation in
:data:`~rb2.host.session.OPERATIONS` and nothing else. There is no path parameter naming a
conversation, a tenant or a table — the URL carries no identifier at all, because the capability
already carries every identifier this surface honours. A route that does not exist cannot be
reached by a path that does not parse.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import stat
import tempfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import capability as cap
from .errors import BadRequest, InsecureTransport, PayloadTooLarge, SessionError
from .observability import host_metrics
from .session import OPERATIONS, SessionAuthority

logger = logging.getLogger("host.session")

#: The URL namespace. Under ``/ragbits/`` with the runtime registration route of agent-image v2, and
#: deliberately nowhere near ``/api/`` — an end-user session must never be able to reach this by
#: being pointed at a different path.
PREFIX = "/ragbits/session/v1"

#: The largest request body this surface accepts, before an operation's own bound applies. It
#: exists so a body is rejected on its ``Content-Length`` rather than after being read into the
#: host's memory.
MAX_BODY_BYTES = 64 * 1024 * 1024

#: The header a terminating proxy uses to report the original scheme. Honoured only when the host
#: says it is behind a proxy it trusts: a client-settable header that decides whether TLS was used
#: is worth nothing unless something strips it first.
FORWARDED_PROTO = "x-forwarded-proto"

#: How much of an upload stays in memory before it spills to a temporary file. A small attachment
#: never touches the disk; a large one never becomes a 32 MiB object on the host's heap while a
#: hundred other turns are running.
SPOOL_BYTES = 1024 * 1024

#: How much of a spooled upload is handed to the store at a time.
SPOOL_READ_BYTES = 1024 * 1024


class Transport(str, Enum):
    """Which channel this router is bound to. Declared by the host, not sniffed per request."""

    #: Filesystem-permissioned local socket; no TLS, because there is no network hop to protect.
    UNIX_SOCKET = "unix_socket"
    #: A network listener; TLS is required and there is no configuration that turns that off
    #: except :attr:`TransportPolicy.allow_plaintext`, which is a development affordance and says
    #: so in its own name and in the log line it emits at every boot.
    NETWORK = "network"


@dataclass(frozen=True)
class TransportPolicy:
    """What this binding requires of a request before a capability is even parsed."""

    transport: Transport = Transport.UNIX_SOCKET

    #: The host terminates TLS itself, or sits behind a proxy whose ``x-forwarded-proto`` it
    #: trusts because that proxy strips a client-supplied one. Off by default: trusting the header
    #: without the proxy is the same as not checking.
    trust_forwarded_proto: bool = False

    #: Serve a network binding without TLS. For a developer running host and runtime on one
    #: machine over loopback, and for nothing else.
    allow_plaintext: bool = False

    max_body_bytes: int = MAX_BODY_BYTES

    def check(self, request: Request) -> None:
        if self.transport is Transport.UNIX_SOCKET:
            return
        if self.allow_plaintext:
            return
        scheme = request.url.scheme
        if self.trust_forwarded_proto:
            scheme = (request.headers.get(FORWARDED_PROTO) or scheme).split(",")[0].strip()
        if scheme not in ("https", "wss"):
            raise InsecureTransport


def session_router(
    authority: SessionAuthority,
    *,
    policy: TransportPolicy | None = None,
    prefix: str = PREFIX,
) -> APIRouter:
    """The runtime-facing surface, as a router the host mounts.

    Takes the authority rather than the database: the router has no way to reach the store except
    through a capability the authority honoured, which is the same statement as "a runtime has no
    database handle", made in code.
    """
    policy = policy or TransportPolicy()
    if policy.transport is Transport.NETWORK and policy.allow_plaintext:
        logger.warning(
            "the conversation-session surface is bound to a network transport with TLS disabled; "
            "capabilities will travel in clear and this is not a supported deployment"
        )
    router = APIRouter(prefix=prefix, tags=["ragbits-session"])

    @router.post("/{operation:path}")
    async def invoke(operation: str, request: Request) -> Response:
        try:
            policy.check(request)
            token = cap.bearer(request.headers)
            if operation == "files.put":
                # The one body that is never buffered here: an upload is handed to the file
                # service as it arrives, so the host's memory holds a chunk and the operation's
                # own cap, not whatever the sender chose to send (ADR 0127 §3, "streamed,
                # size-capped"). The declared length is still refused up front — a sender that
                # announces more than the transport accepts is answered before it sends anything.
                _declared_length(request, policy.max_body_bytes)
                return await _upload(authority, token, request, policy.max_body_bytes)
            body = await _body(request, policy.max_body_bytes)
            answer = await _dispatch(authority, operation, token, request, body)
            _observe_answer(operation, answer)
            return answer
        except SessionError as refusal:
            # Logged at the boundary with the code only: the identifiers a refused request
            # carried are the caller's assertions, and writing them to the host's log is how an
            # unauthenticated party gets to put text there.
            logger.info("conversation-session %s refused: %s", operation, refusal.code)
            return JSONResponse(refusal.as_wire(), status_code=refusal.status)

    return router


def _observe_answer(operation: str, answer: Response) -> None:
    """Count the bytes a read actually put on the wire (T20).

    Taken here because this is where the serialised body already exists: weighing a history page
    inside the operation would mean serialising it twice. Only the reads whose size is not already
    recorded by the operation itself are counted, so no read is weighed on two series.
    """
    if operation not in ("history", "files.get"):
        return
    size = answer.headers.get("content-length")
    if size is not None and size.isdigit():
        host_metrics().read_bytes_served(operation, int(size))


def _declared_length(request: Request, limit: int) -> None:
    """Refuse on ``Content-Length`` alone, before a byte is read."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise PayloadTooLarge


async def _body(request: Request, limit: int) -> bytes:
    _declared_length(request, limit)
    raw = await request.body()
    if len(raw) > limit:
        raise PayloadTooLarge
    return raw


async def _upload(authority: SessionAuthority, token: str, request: Request, limit: int) -> Response:
    """``files.put``, streamed: the request body is never held in the host's memory as one object.

    The body is read chunk by chunk on the event loop — the only place an ASGI body can be read —
    into a spooled temporary file, which keeps a small upload in memory and lets a large one land
    on disk instead of in the host's heap. The cap is decided **during** that read, so a sender
    that promises little and sends much is stopped at the cap rather than after its whole body has
    been accepted. What the store then takes is an iterator over the spool, off the event loop,
    which is the same chunked interface a bucket-backed store would be fed by.
    """
    session = authority.open(token)
    # The capability is checked before a byte is accepted: an upload presented by a forged,
    # expired or revoked capability should cost the host nothing. It is checked *again* when the
    # operation runs — this is an early refusal, not the decision.
    await asyncio.to_thread(lambda: session.scope)
    cap_bytes = _upload_cap(authority, limit)
    with tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES) as spool:
        total = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > cap_bytes:
                raise PayloadTooLarge
            spool.write(chunk)
        spool.seek(0)
        media_type = request.headers.get("content-type") or "application/octet-stream"
        ref = await asyncio.to_thread(session.files_put_stream, _spooled_chunks(spool), media_type)
    return JSONResponse({"ref": ref})


def _upload_cap(authority: SessionAuthority, limit: int) -> int:
    """The smaller of what this transport accepts and what the file service would store.

    Reading the service's own bound here is not the transport deciding policy: it is the transport
    declining to spool bytes the operation is going to refuse anyway. The refusal is the same
    either way (``payload_too_large``), and the service re-checks it.
    """
    files = authority.files
    if files is None:
        return limit
    return min(limit, files.policy.max_bytes)


def _spooled_chunks(spool, chunk_bytes: int = SPOOL_READ_BYTES) -> Iterator[bytes]:
    """The spooled upload, back out in chunks."""
    while True:
        chunk = spool.read(chunk_bytes)
        if not chunk:
            return
        yield chunk


def _json(raw: bytes) -> dict:
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise BadRequest from exc
    if not isinstance(body, dict):
        raise BadRequest
    return body


async def _to_thread_chunks(chunks: Iterator[bytes]) -> AsyncIterator[bytes]:
    """A synchronous chunk iterator, consumed off the event loop.

    Pulling the next chunk is a store call; doing it inline would block the loop for the length of
    a read that a bucket-backed store may make over the network.
    """
    sentinel = object()
    while True:
        chunk = await asyncio.to_thread(next, chunks, sentinel)
        if chunk is sentinel:
            return
        yield chunk


async def _dispatch(authority: SessionAuthority, operation: str, token: str, request: Request, raw: bytes) -> Response:
    """Operation name to method, with the bytes-shaped two treated as bytes.

    ``files.get`` answers with raw bytes, streamed, and ``files.put`` never reaches here at all —
    it is routed straight to :func:`_upload` so its body is streamed rather than buffered. Neither
    leg base64-inflates an attachment through a JSON envelope. Every other operation is JSON in,
    JSON out.
    """

    if operation not in OPERATIONS:
        # Not a 404 with a hint: an unknown operation and a forbidden one answer alike.
        raise BadRequest
    session = authority.open(token)

    if operation == "files.put":  # pragma: no cover - routed before _dispatch, streamed
        raise BadRequest
    if operation == "files.get":
        blob = await asyncio.to_thread(session.files_open, _json(raw).get("ref", ""))
        # Streamed out, so the host never holds a second copy of an attachment on its way to a
        # runtime. ``Content-Length`` is known before the first chunk (the store answers the size
        # with the handle), so the receiver still knows what it is getting.
        return StreamingResponse(
            _to_thread_chunks(blob.chunks),
            media_type=blob.media_type,
            headers={"x-ragbits-blob-ref": blob.ref, "content-length": str(blob.byte_size)},
        )

    body = _json(raw)
    if operation == "history":
        page = await asyncio.to_thread(
            lambda: session.history(after_seq=body.get("after_seq"), limit=body.get("limit"))
        )
        return JSONResponse(page.as_wire())
    if operation == "continuation":
        return JSONResponse((await asyncio.to_thread(session.continuation)).as_wire())
    if operation == "memory":
        return JSONResponse((await asyncio.to_thread(session.memory)).as_wire())
    if operation == "commit_status":
        outcome = await asyncio.to_thread(session.commit_status, body.get("commit_id", ""))
        return JSONResponse(outcome.as_wire())
    if operation == "files.reference":
        ref = await asyncio.to_thread(session.files_reference, body.get("ref", ""))
        return JSONResponse({"ref": ref})
    if operation == "checkpoint":
        staged = await asyncio.to_thread(session.checkpoint, body.get("entries", []))
        return JSONResponse({"staged": staged})
    if operation == "checkpoint.load":
        entries = await asyncio.to_thread(session.checkpoint_load, body.get("kind", ""), body.get("key"))
        return JSONResponse({"entries": entries})
    if operation == "checkpoint.subkeys":
        subkeys = await asyncio.to_thread(session.checkpoint_subkeys, body.get("kind", ""), body.get("key"))
        return JSONResponse({"subkeys": subkeys})
    if operation == "commit":
        outcome = await asyncio.to_thread(
            lambda: session.commit(body.get("record", {}), commit_id=body.get("commit_id"))
        )
        return JSONResponse(outcome.as_wire())
    if operation == "emit":
        await asyncio.to_thread(session.emit, body.get("event", {}))
        return JSONResponse({"emitted": True})
    raise BadRequest  # pragma: no cover - OPERATIONS and the branches above are checked in tests


async def _to_thread_chunks(chunks: Iterator[bytes]) -> AsyncIterator[bytes]:
    """A synchronous chunk iterator, consumed off the event loop.

    Pulling the next chunk is a store call; doing it inline would block the loop for the length
    of a read that a bucket-backed store may make over the network.
    """
    sentinel = object()
    while True:
        chunk = await asyncio.to_thread(next, chunks, sentinel)
        if chunk is sentinel:
            return
        yield chunk


# --- the local socket ---------------------------------------------------------------------------

#: The socket's own mode: owner and group read/write, world nothing. The group is what lets a
#: runtime running as another user reach its host without either of them being root.
SOCKET_MODE = 0o660

#: The directory's mode. ``0700`` on the host's own user: a socket is only as private as the path
#: to it, and a world-traversable directory would make the socket's own mode decorative.
SOCKET_DIR_MODE = 0o700


def unix_socket_listener(path: str | Path, *, group: int | None = None, backlog: int = 128) -> socket.socket:
    """A bound, listening Unix socket with the permissions this surface requires.

    Returns the socket rather than serving on it, so the host hands it to whichever server it
    runs (``uvicorn.run(..., fd=sock.fileno())``) and owns its lifetime.

    The order matters and is the reason this is a function rather than three lines at a call site:
    the directory is created (or tightened) **before** the socket is bound, and the socket is
    chmod'ed **before** ``listen()``, so there is no instant in which a connectable socket has
    default permissions. A stale socket file from a crashed host is removed, but only after it is
    confirmed to be a socket — a regular file at that path is a misconfiguration, and deleting it
    would be this function destroying data to make its own job easier.
    """
    target = Path(path)
    directory = target.parent
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, SOCKET_DIR_MODE)
    if target.exists():
        if not stat.S_ISSOCK(target.lstat().st_mode):
            raise ValueError(f"{target} exists and is not a socket; refusing to replace it")
        target.unlink()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(target))
        if group is not None:
            os.chown(target, -1, group)
        os.chmod(target, SOCKET_MODE)
        sock.listen(backlog)
    except BaseException:
        sock.close()
        target.unlink(missing_ok=True)
        raise
    return sock


def socket_is_private(path: str | Path) -> bool:
    """Whether a socket and the directory holding it are as closed as this surface needs.

    A check a host can assert at boot and an operator can run against a running deployment: the
    socket grants nothing to other users, and its directory grants them no way to reach it.
    """
    target = Path(path)
    if not target.exists() or not stat.S_ISSOCK(target.lstat().st_mode):
        return False
    return not (target.lstat().st_mode & stat.S_IRWXO) and not (target.parent.stat().st_mode & stat.S_IRWXO)
