"""One ``pi --mode rpc`` process: JSONL commands in on stdin, responses and events out on stdout.

Pi's RPC framing is strict JSONL with LF as the only record separator — ``U+2028``/``U+2029`` are
legal inside a JSON string and must not split a record — so stdout is split on ``b"\\n"`` here
rather than through a text-mode line reader. A record carries a whole message (``agent_end`` carries
every message of the run, images included), so there is no line-length limit either: the reader
buffers until it sees a newline, however long that takes.

Three kinds of record come out (see Pi's ``docs/rpc.md``):

- ``{"type": "response", "id": ..., "command": ..., "success": ...}`` — the answer to a command we
  sent with that ``id``; :meth:`PiProcess.request` awaits it;
- ``{"type": "extension_ui_request", ...}`` — an extension asking the client something; the adapter
  answers the tool bridge's requests (``connected_tools``) and cancels every other dialog;
- everything else is an agent event, handed to the caller by :meth:`PiProcess.next_record`.

The process is the turn's: the adapter starts one per turn and closes it when the turn ends, so a
crash costs exactly the turn it happened in and there is nothing to restart (ADR 0249).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections import deque
from collections.abc import Mapping, Sequence
from itertools import count
from typing import Any

logger = logging.getLogger("serve")

#: How much of stderr is kept for an error message — Pi prints warnings there, and a crash's reason.
_STDERR_TAIL_LINES = 40
_READ_CHUNK = 64 * 1024


class PiProcessError(RuntimeError):
    """The ``pi`` process could not be started, exited mid-turn, or refused a command."""


class PiProcess:
    """An async client for one ``pi --mode rpc`` subprocess.

    Not reusable: :meth:`start` once, read :meth:`next_record` until the turn settles, :meth:`close`.
    Writes are serialised by a lock because tool-bridge replies are sent from their own tasks while
    the turn's loop may be sending an ``abort``.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self._proc: asyncio.subprocess.Process | None = None
        self._ids = count(1)
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._records: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._stderr: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
        self._write_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[None]] = []
        self._eof = False

    # --- lifecycle --------------------------------------------------------------------------------

    async def start(self) -> None:
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd,
                env=self.env,
            )
        except FileNotFoundError as exc:
            raise PiProcessError(
                f"the Pi CLI was not found ({self.argv[0]!r}); install it (npm i -g @earendil-works/pi-coding-agent) "
                "or point PiAgentAdapter(command=...) at it"
            ) from exc
        self._tasks = [
            asyncio.create_task(self._read_stdout(), name="pi-rpc-stdout"),
            asyncio.create_task(self._read_stderr(), name="pi-rpc-stderr"),
        ]

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode if self._proc is not None else None

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    async def close(self, *, grace: float = 3.0) -> None:
        """End the process: close stdin (Pi exits on EOF), then terminate, then kill.

        Safe to call more than once and from a cancelled turn's ``finally`` — each wait is bounded,
        so a wedged process costs at most ``2 * grace`` seconds and is then killed.
        """
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            for signal_it in (None, proc.terminate, proc.kill):
                if signal_it is not None:
                    with contextlib.suppress(ProcessLookupError):
                        signal_it()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=grace)
                    break
                except asyncio.TimeoutError:
                    continue
        for task in self._tasks:
            if not task.done():
                task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._fail_pending(PiProcessError("the Pi process was closed"))

    # --- commands ---------------------------------------------------------------------------------

    async def send(self, command: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise PiProcessError("the Pi process is not running")
        line = (json.dumps(command, ensure_ascii=False) + "\n").encode()
        async with self._write_lock:
            try:
                proc.stdin.write(line)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise PiProcessError(self.exit_message("the Pi process closed its input")) from exc

    async def request(self, command: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        """Send ``command`` with a fresh ``id`` and return its ``response`` record.

        Raises :class:`PiProcessError` when Pi answers ``success: false``, or when the process
        exits before answering.
        """
        request_id = f"ragbits-{next(self._ids)}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self.send({**command, "id": request_id})
            response = await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(request_id, None)
        if not response.get("success", False):
            raise PiProcessError(f"Pi refused {command.get('type')!r}: {response.get('error') or 'unknown error'}")
        return response

    async def next_record(self) -> dict[str, Any] | None:
        """The next event or extension UI request, in order; ``None`` once stdout has closed."""
        if self._eof:
            return None
        record = await self._records.get()
        if record is None:
            self._eof = True
        return record

    # --- reading ----------------------------------------------------------------------------------

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        stdout = self._proc.stdout
        buffer = b""
        try:
            while True:
                chunk = await stdout.read(_READ_CHUNK)
                if not chunk:
                    break
                buffer += chunk
                while (newline := buffer.find(b"\n")) != -1:
                    line, buffer = buffer[:newline], buffer[newline + 1 :]
                    self._dispatch(line)
            if buffer.strip():
                self._dispatch(buffer)
        finally:
            await self._proc.wait()
            self._fail_pending(PiProcessError(self.exit_message("the Pi process exited before answering")))
            self._records.put_nowait(None)

    def _dispatch(self, line: bytes) -> None:
        line = line.rstrip(b"\r")
        if not line.strip():
            return
        try:
            record = json.loads(line)
        except ValueError:
            # Pi owns stdout in RPC mode, but a misbehaving extension could still print to it.
            logger.warning("ignoring a non-JSON line from pi: %r", line[:200])
            return
        if not isinstance(record, dict):
            return
        if record.get("type") == "response":
            future = self._pending.get(str(record.get("id")))
            if future is not None and not future.done():
                future.set_result(record)
            return
        self._records.put_nowait(record)

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        while line := await self._proc.stderr.readline():
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self._stderr.append(text)
                logger.debug("pi stderr: %s", text)

    def _fail_pending(self, error: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)

    def exit_message(self, what: str) -> str:
        """``what``, with the exit code and the tail of stderr once the process has exited."""
        code = self.returncode
        tail = self.stderr_tail
        message = f"{what} (exit code {code})" if code is not None else what
        return f"{message}: {tail}" if tail else message
