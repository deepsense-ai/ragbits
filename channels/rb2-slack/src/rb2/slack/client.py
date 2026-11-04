"""The outbound side: what the channel says to Slack, behind one small protocol.

``SlackClient`` names the calls the channel makes — and nothing else — so a test can hand the
channel a recorder and the handler is proven against the protocol, not against ``slack_sdk``.
``SdkSlackClient`` is the one real implementation, over ``slack_sdk``'s ``AsyncWebClient``.

The bot token is asked for on **every** call (:class:`RotatingWebClient`), never captured when the
client is built: a token Slack rotates is fresh on the next call after the rotation (ADR 0178).

Streaming: Slack's ``chat.startStream`` / ``chat.appendStream`` / ``chat.stopStream`` (2025) render an
answer as it is produced, which is what the runtime's typed AG-UI events are for. A deployment or a
channel type where the stream methods fail is answered with one ``chat.postMessage`` instead —
``SlackApiUnsupported`` is the signal to fall back, never an error the person sees.

The native agent experience (``docs.slack.dev/ai/agent-sessions``) is a second, additive protocol:
:class:`AgentClient` — agent-session status and title (``agents.sessions.setStatus`` / ``rename``),
suggested prompts, chunked streams (task cards, plans, blocks — ``chunks.py``) and closing a stream
into a session status. ``SdkSlackClient`` implements both; a client that implements only
:class:`SlackClient` (an older test double) is still a complete channel client, and the session
lifecycle (``sessions.py``) falls back to the legacy ``set_status`` for it. A native call raises
``SlackApiUnsupported`` when Slack says the method is not offered to this app at all, and
:class:`SlackCallFailed` for any other refusal — :class:`StreamNotOpen` when the stream it names was
already finalised (stopped by the person's Stop, or timed out).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from .chunks import Chunk, SuggestedPrompt, TaskDisplayMode, chunk_payloads
from .tokens import TokenProvider, as_provider

logger = logging.getLogger("serve")


class SlackApiUnsupported(Exception):
    """A Slack method this workspace or channel type does not offer — fall back, do not fail."""


class SlackCallFailed(Exception):
    """Slack refused a native call for a reason other than not offering it — a channel the bot is
    not in, a rate limit, an outage. ``error`` is Slack's error code."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


class StreamNotOpen(SlackCallFailed):
    """The stream is no longer streaming — the person pressed Stop, or Slack's ten-minute limit
    finalised it. Nothing more can be appended; whatever is left is a new message, or nothing."""


#: An agent session's lifecycle state: working (``processing`` — the loading UX and the Stop
#: button), ready for the next prompt (``active``), waiting on the person (``suspended``), or over
#: (``closed``).
SessionStatus = Literal["processing", "active", "suspended", "closed"]

#: Errors meaning "this app is not offered the method at all" — not an agent, the feature off for
#: the workspace, a scope never granted — as opposed to a refusal about one channel or one moment.
_NOT_OFFERED = frozenset(
    {
        "unknown_method",
        "feature_disabled",
        "not_allowed_token_type",
        "missing_scope",
        "method_deprecated",
        "deprecated_endpoint",
        "enterprise_is_restricted",
    }
)
#: A stream Slack already finalised — Stop pressed on it (``stopped_by_user``), its ten minutes up, or
#: closed already (``message_not_in_streaming_state``). Not proof of *whose* Stop: a channel decides
#: that from the ``agent_session_stopped`` event it accepted, never from this answer.
_STREAM_CLOSED = frozenset({"message_not_in_streaming_state", "stopped_by_user"})
#: Errors on *opening* a stream that mean "no stream of this kind here" — the channel type takes none,
#: or not in chunks — so a renderer falls back to the next mode rather than fail. A rate limit, an
#: auth failure or a channel the bot is not in is none of these: it is a :class:`SlackCallFailed`.
_STREAM_REFUSED = frozenset(
    {
        "channel_type_not_supported",
        "invalid_chunks",
        "streaming_mode_mismatch",
        "cannot_provide_both_markdown_text_and_chunks",
        "restricted_action_thread_only_channel",
        "restricted_action_non_threadable_channel",
    }
)


class RotatingWebClient(AsyncWebClient):
    """``AsyncWebClient`` that asks its :class:`~rb2.slack.tokens.TokenProvider` for the bot
    token on every API call — ``files_upload_v2``'s several calls and a listener's own calls
    included — instead of holding one token from construction."""

    def __init__(self, provider: TokenProvider, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.provider = provider

    async def api_call(self, api_method: str, **kwargs: Any) -> AsyncSlackResponse:  # type: ignore[override]
        headers = dict(kwargs.pop("headers", None) or {})
        headers["Authorization"] = f"Bearer {await self.provider.token()}"
        return await super().api_call(api_method, headers=headers, **kwargs)


@dataclass(frozen=True)
class Download:
    """A file fetched from Slack: the HTTP status, the response's content type and the bytes."""

    status_code: int
    content_type: str
    data: bytes


class DownloadTooLarge(Exception):
    """The file outgrew the cap while it was downloading — Slack's declared size is advisory."""


@runtime_checkable
class FileUploader(Protocol):
    """A client that can put a file's bytes into a thread (``files_upload_v2``; scope
    ``files:write``) — how a file the turn produced reaches Slack (``delivery.py``)."""

    async def upload_data(self, *, channel: str, thread_ts: str, data: bytes, filename: str, title: str) -> None: ...


class SlackClient(Protocol):
    """What the channel says to Slack. Every text is Slack markdown; every call is awaited off the
    request path (the handler runs on the channel's own task)."""

    @property
    def web(self) -> AsyncWebClient:
        """The SDK client under this one, for what the protocol does not name — a listener's own
        calls (``listeners.py``). It asks the token provider on every call too."""
        ...

    async def bot_user_id(self) -> str: ...

    async def post_message(
        self, *, channel: str, thread_ts: str, text: str, blocks: list[dict[str, Any]] | None = None
    ) -> str | None:
        """Post in the thread; returns the message's ``ts``. With ``blocks``, ``text`` is the
        notification and accessibility fallback (mrkdwn)."""
        ...

    async def upload_file(self, *, channel: str, thread_ts: str, content: str, filename: str, title: str) -> None:
        """Upload a text file into the thread (``files_upload_v2``; scope ``files:write``)."""
        ...

    async def post_ephemeral(
        self, *, channel: str, user: str, thread_ts: str, text: str, blocks: list[dict[str, Any]] | None = None
    ) -> None:
        """A message only ``user`` sees, in the thread — where the channel's buttons go."""
        ...

    async def delete_message(self, *, channel: str, ts: str) -> None:
        """Delete one of the bot's own messages (``chat.delete``)."""
        ...

    async def respond(
        self,
        response_url: str,
        *,
        text: str,
        replace_original: bool = True,
        delete_original: bool = False,
        thread_ts: str | None = None,
        blocks: list[dict] | None = None,
    ) -> None:
        """Answer an interaction through its ``response_url`` — the only way to change an
        ephemeral message, which ``chat.update`` cannot reach. ``replace_original`` swaps the
        message (its buttons with it) for ``text``; ``delete_original`` removes it instead. ``thread_ts``
        keeps the answer in the clicked message's thread; ``blocks`` replace it with blocks, ``text`` the fallback."""
        ...

    async def download_file(self, url: str, *, max_bytes: int) -> Download:
        """Fetch a file a message carried with the bot token (scope ``files:read``); raises
        :class:`DownloadTooLarge` past ``max_bytes``."""
        ...

    async def start_stream(
        self, *, channel: str, thread_ts: str, recipient_team_id: str, recipient_user_id: str, text: str
    ) -> str:
        """Open a streamed reply in the thread; returns the stream message's ``ts``."""
        ...

    async def append_stream(self, *, channel: str, ts: str, text: str) -> None: ...

    async def stop_stream(self, *, channel: str, ts: str, text: str) -> None: ...

    async def set_status(self, *, channel: str, thread_ts: str, status: str) -> None:
        """The assistant's status line under the composer ("is thinking…"); empty clears it."""
        ...


@runtime_checkable
class AgentClient(Protocol):
    """The native agent experience's calls (``docs.slack.dev/ai/agent-sessions``), beside
    :class:`SlackClient`. Every one is about a thread: ``channel`` plus the thread root's ``ts``."""

    async def set_session_status(
        self,
        *,
        channel: str,
        thread_ts: str,
        status: SessionStatus,
        title: str | None = None,
        initiator_user_id: str | None = None,
    ) -> str | None:
        """Set the thread's agent session to ``status``, creating the session if there is none —
        ``title`` and ``initiator_user_id`` count only then. Returns the session-level status Slack
        reports (another agent in the same session can keep it ``processing``)."""
        ...

    async def rename_session(self, *, channel: str, thread_ts: str, title: str) -> None:
        """Rename the thread's agent session (1–200 characters)."""
        ...

    async def set_suggested_prompts(
        self,
        *,
        channel: str,
        prompts: Sequence[SuggestedPrompt],
        title: str | None = None,
        thread_ts: str | None = None,
    ) -> None:
        """The prompts at the top of the agent's Messages tab (``thread_ts`` is not needed under
        ``agent_view``)."""
        ...

    async def open_stream(
        self,
        *,
        channel: str,
        thread_ts: str,
        recipient_team_id: str,
        recipient_user_id: str,
        chunks: Sequence[Chunk | Mapping[str, Any]],
        task_display_mode: TaskDisplayMode = "timeline",
    ) -> str:
        """Open a chunk-mode stream in the thread; returns its message ``ts``. A stream opened here
        takes chunks for its whole life (``MarkdownText`` for its text)."""
        ...

    async def append_chunks(self, *, channel: str, ts: str, chunks: Sequence[Chunk | Mapping[str, Any]]) -> None: ...

    async def close_stream(
        self,
        *,
        channel: str,
        ts: str,
        text: str | None = None,
        chunks: Sequence[Chunk | Mapping[str, Any]] = (),
        blocks: Sequence[dict[str, Any]] | None = None,
        session_status: SessionStatus | None = None,
    ) -> None:
        """Finalise a stream of either mode — ``text`` for a Markdown stream, ``chunks`` for a chunk
        one — with ``blocks`` rendered under it (up to 50) and the session left in
        ``session_status`` (Slack's default is ``active``; ``suspended`` when the agent waits on the
        person, ``processing`` when another stream follows)."""
        ...

    async def update_message(
        self, *, channel: str, ts: str, text: str, blocks: Sequence[dict[str, Any]] | None = None
    ) -> None:
        """Replace one of the bot's own messages (``chat.update``) — a plan block's progress."""
        ...


class SdkSlackClient:
    """The real client: a :class:`RotatingWebClient` over this app's bot token (a string, or a
    provider Slack rotates)."""

    def __init__(self, bot_token: str | TokenProvider) -> None:
        self.tokens = as_provider(bot_token)
        self._web = RotatingWebClient(self.tokens)
        self._warned: set[str] = set()

    @property
    def web(self) -> AsyncWebClient:
        """The underlying client, for what the protocol does not name (a listener's own calls)."""
        return self._web

    async def bot_user_id(self) -> str:
        response = await self._web.auth_test()
        return str(response["user_id"])

    async def post_message(
        self, *, channel: str, thread_ts: str, text: str, blocks: list[dict[str, Any]] | None = None
    ) -> str | None:
        # Never unfurled: an answer can carry a link the model was led to write, and an unfurl is Slack
        # fetching it — query string and all — without anyone clicking.
        response = await self._web.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=text, blocks=blocks, unfurl_links=False, unfurl_media=False
        )
        ts = response.get("ts")
        return str(ts) if ts else None

    async def post_ephemeral(
        self, *, channel: str, user: str, thread_ts: str, text: str, blocks: list[dict[str, Any]] | None = None
    ) -> None:
        await self._web.chat_postEphemeral(channel=channel, user=user, thread_ts=thread_ts, text=text, blocks=blocks)

    async def delete_message(self, *, channel: str, ts: str) -> None:
        await self._web.chat_delete(channel=channel, ts=ts)

    async def respond(
        self,
        response_url: str,
        *,
        text: str,
        replace_original: bool = True,
        delete_original: bool = False,
        thread_ts: str | None = None,
        blocks: list[dict] | None = None,
    ) -> None:
        if not _is_response_url(response_url):
            raise ValueError("not a Slack response URL")
        payload: dict[str, Any] = (
            {"delete_original": True} if delete_original else {"text": text, "replace_original": replace_original}
        )
        if thread_ts and not delete_original:
            payload["thread_ts"] = thread_ts
        if blocks and not delete_original:
            payload["blocks"] = blocks
        # A response_url is a capability to post in the conversation, so what this raises never
        # names it: neither httpx's status error nor a transport error reaches a log with it.
        try:
            async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT_S) as http:
                response = await http.post(response_url, json=payload)
        except httpx.HTTPError as exc:
            raise SlackCallFailed(f"response_url unreachable ({type(exc).__name__})") from None
        if response.is_error:
            raise SlackCallFailed(f"response_url answered {response.status_code}")

    async def download_file(self, url: str, *, max_bytes: int) -> Download:
        if not _is_slack_file_url(url):
            # The bot token goes to Slack and nowhere else, whatever an event names as the file's URL.
            raise ValueError("not a Slack file URL")
        headers = {"Authorization": f"Bearer {await self.tokens.token()}"}
        async with (
            httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT_S, follow_redirects=True) as http,
            http.stream("GET", url, headers=headers) as response,
        ):
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise DownloadTooLarge(url)
            return Download(response.status_code, response.headers.get("content-type", ""), bytes(data))

    async def upload_file(self, *, channel: str, thread_ts: str, content: str, filename: str, title: str) -> None:
        await self._web.files_upload_v2(
            channel=channel, thread_ts=thread_ts, content=content, filename=filename, title=title
        )

    async def upload_data(self, *, channel: str, thread_ts: str, data: bytes, filename: str, title: str) -> None:
        await self._web.files_upload_v2(
            channel=channel, thread_ts=thread_ts, content=data, filename=filename, title=title
        )

    async def start_stream(
        self, *, channel: str, thread_ts: str, recipient_team_id: str, recipient_user_id: str, text: str
    ) -> str:
        try:
            response = await self._web.chat_startStream(
                channel=channel,
                thread_ts=thread_ts,
                markdown_text=text or None,
                recipient_team_id=recipient_team_id,
                recipient_user_id=recipient_user_id,
            )
        except SlackApiError as exc:
            # A workspace or channel type without streams, or a scope the app was not granted, is a
            # fallback; anything else (a rate limit, an auth failure) is a failure the renderer treats
            # as one — still answered with a posted message, and logged as what it is.
            raise stream_open_error(exc) from exc
        return str(response["ts"])

    async def append_stream(self, *, channel: str, ts: str, text: str) -> None:
        try:
            await self._web.chat_appendStream(channel=channel, ts=ts, markdown_text=text)
        except SlackApiError as exc:
            raise stream_call_error(exc) from exc

    async def stop_stream(self, *, channel: str, ts: str, text: str) -> None:
        try:
            await self._web.chat_stopStream(channel=channel, ts=ts, markdown_text=text or None)
        except SlackApiError as exc:
            raise stream_call_error(exc) from exc

    async def set_status(self, *, channel: str, thread_ts: str, status: str) -> None:
        await self._web.assistant_threads_setStatus(channel_id=channel, thread_ts=thread_ts, status=status)

    # --- the native agent experience (AgentClient) -------------------------------------------------

    async def set_session_status(
        self,
        *,
        channel: str,
        thread_ts: str,
        status: SessionStatus,
        title: str | None = None,
        initiator_user_id: str | None = None,
    ) -> str | None:
        payload: dict[str, Any] = {"channel_id": channel, "thread_ts": thread_ts, "status": status}
        if title:
            payload["title"] = session_title_text(title)
        if initiator_user_id:
            payload["initiator_user_id"] = initiator_user_id
        response = await self._native("agents.sessions.setStatus", payload)
        reported = response.get("status")
        return str(reported) if reported else None

    async def rename_session(self, *, channel: str, thread_ts: str, title: str) -> None:
        await self._native(
            "agents.sessions.rename",
            {"channel_id": channel, "thread_ts": thread_ts, "title": session_title_text(title)},
        )

    async def set_suggested_prompts(
        self,
        *,
        channel: str,
        prompts: Sequence[SuggestedPrompt],
        title: str | None = None,
        thread_ts: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {"channel_id": channel, "prompts": [prompt.payload() for prompt in prompts]}
        if title:
            payload["title"] = title
        if thread_ts:
            payload["thread_ts"] = thread_ts
        await self._native("assistant.threads.setSuggestedPrompts", payload)

    async def open_stream(
        self,
        *,
        channel: str,
        thread_ts: str,
        recipient_team_id: str,
        recipient_user_id: str,
        chunks: Sequence[Chunk | Mapping[str, Any]],
        task_display_mode: TaskDisplayMode = "timeline",
    ) -> str:
        response = await self._native(
            "chat.startStream",
            {
                "channel": channel,
                "thread_ts": thread_ts,
                "recipient_team_id": recipient_team_id,
                "recipient_user_id": recipient_user_id,
                "chunks": chunk_payloads(chunks),
                "task_display_mode": task_display_mode,
            },
            unsupported=_NOT_OFFERED | _STREAM_REFUSED,
        )
        return str(response["ts"])

    async def append_chunks(self, *, channel: str, ts: str, chunks: Sequence[Chunk | Mapping[str, Any]]) -> None:
        await self._native("chat.appendStream", {"channel": channel, "ts": ts, "chunks": chunk_payloads(chunks)})

    async def close_stream(
        self,
        *,
        channel: str,
        ts: str,
        text: str | None = None,
        chunks: Sequence[Chunk | Mapping[str, Any]] = (),
        blocks: Sequence[dict[str, Any]] | None = None,
        session_status: SessionStatus | None = None,
    ) -> None:
        payload: dict[str, Any] = {"channel": channel, "ts": ts}
        if chunks:
            payload["chunks"] = chunk_payloads(chunks)
        elif text:
            payload["markdown_text"] = text
        if blocks:
            payload["blocks"] = list(blocks)
        if session_status:
            payload["session_status"] = session_status
        await self._native("chat.stopStream", payload)

    async def update_message(
        self, *, channel: str, ts: str, text: str, blocks: Sequence[dict[str, Any]] | None = None
    ) -> None:
        await self._native(
            "chat.update", {"channel": channel, "ts": ts, "text": text, **({"blocks": list(blocks)} if blocks else {})}
        )

    async def _native(
        self, method: str, payload: dict[str, Any], *, unsupported: frozenset[str] = _NOT_OFFERED
    ) -> AsyncSlackResponse:
        """One native call as JSON (chunks and blocks are nested), with Slack's refusal sorted into
        not-offered (:class:`SlackApiUnsupported` — ``unsupported`` names which errors mean that for
        this method), stream-finalised (:class:`StreamNotOpen`) and the rest (:class:`SlackCallFailed`).
        A warning Slack attaches is logged once per kind — the missing ``agent_session_stopped``
        subscription, which leaves the person no Stop button, is the one that matters."""
        try:
            response = await self._web.api_call(method, json=payload)
        except SlackApiError as exc:
            error = _error_of(exc)
            if error in unsupported:
                raise SlackApiUnsupported(f"{method}: {error}") from exc
            if error in _STREAM_CLOSED:
                raise StreamNotOpen(error) from exc
            raise SlackCallFailed(error) from exc
        for warning in _warnings_of(response):
            if warning not in self._warned:
                self._warned.add(warning)
                logger.warning("Slack: %s answered with warning %s", method, warning)
        return response


_DOWNLOAD_TIMEOUT_S = 30.0
#: A session's title, in Slack's limit.
_MAX_TITLE = 200


def session_title_text(title: str) -> str:
    """A session title as Slack will show it. Slack turns a title's ``#`` and ``:`` into ``_`` (and only
    those), so they are written the way a person would read them: ``C# tips`` reads ``C tips``,
    ``a: b`` reads ``a – b`` and ``10:30`` reads ``10.30``."""
    text = title.replace("#", "").replace(": ", " – ").replace(":", ".")
    return " ".join(text.split())[:_MAX_TITLE]


def stream_open_error(exc: SlackApiError) -> Exception:
    """Slack refusing to *open* a stream, sorted: :class:`SlackApiUnsupported` when no stream of the
    kind is offered here (fall back to the next mode), :class:`SlackCallFailed` for anything else."""
    error = _error_of(exc)
    return SlackApiUnsupported(error) if error in _NOT_OFFERED | _STREAM_REFUSED else SlackCallFailed(error)


def stream_call_error(exc: SlackApiError) -> SlackCallFailed:
    """Slack refusing an append or a stop: :class:`StreamNotOpen` when it already finalised the
    stream, :class:`SlackCallFailed` otherwise."""
    error = _error_of(exc)
    return StreamNotOpen(error) if error in _STREAM_CLOSED else SlackCallFailed(error)


def _warnings_of(response: Any) -> list[str]:
    try:
        found = [response.get("warning")] if response.get("warning") else []
        metadata = response.get("response_metadata") or {}
        found.extend(metadata.get("warnings") or [])
    except Exception:
        return []
    return [str(w) for warning in found for w in str(warning).split(",") if w]


def _is_slack_file_url(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "slack.com" or host.endswith(".slack.com"))


def _is_response_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.hostname or "").lower() == "hooks.slack.com"


def _error_of(exc: SlackApiError) -> str:
    response: Any = getattr(exc, "response", None)
    try:
        return str(response.get("error") or exc)
    except Exception:
        return str(exc)
