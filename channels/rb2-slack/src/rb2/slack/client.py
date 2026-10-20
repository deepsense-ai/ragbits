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
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from .tokens import TokenProvider, as_provider

logger = logging.getLogger("serve")


class SlackApiUnsupported(Exception):
    """A Slack method this workspace or channel type does not offer — fall back, do not fail."""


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

    async def respond(self, response_url: str, *, text: str, replace_original: bool = True) -> None:
        """Answer an interaction through its ``response_url`` — the only way to change an
        ephemeral message, which ``chat.update`` cannot reach. ``replace_original`` swaps the
        message (its buttons with it) for ``text``."""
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


class SdkSlackClient:
    """The real client: a :class:`RotatingWebClient` over this app's bot token (a string, or a
    provider Slack rotates)."""

    def __init__(self, bot_token: str | TokenProvider) -> None:
        self.tokens = as_provider(bot_token)
        self._web = RotatingWebClient(self.tokens)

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
        response = await self._web.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, blocks=blocks)
        ts = response.get("ts")
        return str(ts) if ts else None

    async def post_ephemeral(
        self, *, channel: str, user: str, thread_ts: str, text: str, blocks: list[dict[str, Any]] | None = None
    ) -> None:
        await self._web.chat_postEphemeral(channel=channel, user=user, thread_ts=thread_ts, text=text, blocks=blocks)

    async def delete_message(self, *, channel: str, ts: str) -> None:
        await self._web.chat_delete(channel=channel, ts=ts)

    async def respond(self, response_url: str, *, text: str, replace_original: bool = True) -> None:
        if not _is_response_url(response_url):
            raise ValueError("not a Slack response URL")
        async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT_S) as http:
            response = await http.post(response_url, json={"text": text, "replace_original": replace_original})
            response.raise_for_status()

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
            # Whatever the reason — an older workspace, a channel type the method refuses, a scope the
            # app was not granted — the answer is one plain message, and the log says why.
            raise SlackApiUnsupported(_error_of(exc)) from exc
        return str(response["ts"])

    async def append_stream(self, *, channel: str, ts: str, text: str) -> None:
        await self._web.chat_appendStream(channel=channel, ts=ts, markdown_text=text)

    async def stop_stream(self, *, channel: str, ts: str, text: str) -> None:
        await self._web.chat_stopStream(channel=channel, ts=ts, markdown_text=text or None)

    async def set_status(self, *, channel: str, thread_ts: str, status: str) -> None:
        await self._web.assistant_threads_setStatus(channel_id=channel, thread_ts=thread_ts, status=status)


_DOWNLOAD_TIMEOUT_S = 30.0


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
