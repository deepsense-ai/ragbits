"""The outbound side: what the channel says to Slack, behind one small protocol.

``SlackClient`` names the six calls the channel makes — and nothing else — so a test can hand the
channel a recorder and the handler is proven against the protocol, not against ``slack_sdk``.
``SdkSlackClient`` is the one real implementation, over ``slack_sdk``'s ``AsyncWebClient``.

Streaming: Slack's ``chat.startStream`` / ``chat.appendStream`` / ``chat.stopStream`` (2025) render an
answer as it is produced, which is what the runtime's typed AG-UI events are for. A deployment or a
channel type where the stream methods fail is answered with one ``chat.postMessage`` instead —
``SlackApiUnsupported`` is the signal to fall back, never an error the person sees.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

logger = logging.getLogger("serve")


class SlackApiUnsupported(Exception):
    """A Slack method this workspace or channel type does not offer — fall back, do not fail."""


class SlackClient(Protocol):
    """What the channel says to Slack. Every text is Slack markdown; every call is awaited off the
    request path (the handler runs on the channel's own task)."""

    async def bot_user_id(self) -> str: ...

    async def post_message(self, *, channel: str, thread_ts: str, text: str) -> None: ...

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
    """The real client: ``slack_sdk.web.async_client.AsyncWebClient`` with this app's bot token."""

    def __init__(self, bot_token: str) -> None:
        self._web = AsyncWebClient(token=bot_token)

    async def bot_user_id(self) -> str:
        response = await self._web.auth_test()
        return str(response["user_id"])

    async def post_message(self, *, channel: str, thread_ts: str, text: str) -> None:
        await self._web.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)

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


def _error_of(exc: SlackApiError) -> str:
    response: Any = getattr(exc, "response", None)
    try:
        return str(response.get("error") or exc)
    except Exception:
        return str(exc)
