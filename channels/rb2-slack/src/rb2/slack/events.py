"""The inbound side of Slack's Events API, framework-free: is this request Slack's, and is this
event a message someone addressed to the bot?

Nothing here knows who the person is — that is the identity seam's question, asked by the handler
with the ``(team, user)`` this module extracts. What it decides is narrower and entirely Slack's
shape: the request signature, the workspace, the event types that carry a person's words, and the
filters that keep the bot from answering itself, an edit, or a channel conversation it was not part
of.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from slack_sdk.signature import SignatureVerifier

#: Event types that carry a person's message. ``app_mention`` is the bot being named in a channel;
#: ``message`` covers DMs (``channel_type`` ``im``/``mpim``) and, with the ``message.channels``
#: subscription, every message in a channel the bot is in — which is why the filters below exist.
_MESSAGE_TYPES = frozenset({"message", "app_mention"})
_DIRECT_CHANNEL_TYPES = frozenset({"im", "mpim"})

_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")


@dataclass(frozen=True)
class SlackFile:
    """One file a message carried, as Slack describes it — read only when the application takes
    uploads (``attachments.py``)."""

    id: str
    name: str
    mimetype: str
    size: int | None
    mode: str | None
    url_private_download: str | None

    @classmethod
    def of(cls, raw: dict) -> SlackFile:
        size = raw.get("size")
        return cls(
            id=str(raw.get("id") or ""),
            name=str(raw.get("name") or raw.get("title") or raw.get("id") or "attachment"),
            mimetype=str(raw.get("mimetype") or ""),
            size=size if isinstance(size, int) and not isinstance(size, bool) else None,
            mode=raw.get("mode"),
            url_private_download=raw.get("url_private_download") or raw.get("url_private"),
        )


@dataclass(frozen=True)
class InboundMessage:
    """One message a person addressed to the bot, reduced to what a turn needs.

    ``thread_ts`` is the Slack thread the reply belongs in — the message's own ``ts`` when it started
    one — and is the conversation key; ``ts`` alone is the retry-guard key. ``is_mention`` says the
    bot was named explicitly; ``text`` has the mention removed.
    """

    team_id: str
    channel_id: str
    channel_type: str | None
    user_id: str
    ts: str
    thread_ts: str
    text: str
    is_mention: bool
    #: The message carried files (``subtype=file_share``). ``text`` may be empty then.
    has_files: bool = False
    #: What Slack says about those files; read into the turn where the application takes uploads.
    files: tuple[SlackFile, ...] = ()

    @property
    def is_direct(self) -> bool:
        return self.channel_type in _DIRECT_CHANNEL_TYPES

    @property
    def starts_thread(self) -> bool:
        return self.thread_ts == self.ts


def verify_signature(signing_secret: str, body: bytes, timestamp: str | None, signature: str | None) -> bool:
    """Whether Slack signed ``body`` with this app's signing secret, within Slack's five-minute
    replay window (``X-Slack-Request-Timestamp`` / ``X-Slack-Signature``). A timestamp that is not a
    number is an unsigned request, not a server error — ``slack_sdk`` would raise on it."""
    try:
        return SignatureVerifier(signing_secret).is_valid(body, timestamp, signature)
    except (ValueError, TypeError):
        return False


def inbound_message(envelope: dict, *, team_id: str, bot_user_id: str | None) -> InboundMessage | None:
    """The message in an ``event_callback`` envelope that the bot should answer, or ``None``.

    ``None`` for: anything but an event callback; another workspace (the one configured team is the
    trust boundary — a Slack Connect guest from elsewhere is another workspace too); an event type
    that is not a message; a message with a ``subtype`` (edits, deletions, joins, bot posts) — except
    ``file_share``, a person's message with attachments, which passes with ``has_files`` set; a bot's
    own message (``bot_id``, or ``user`` equal to this bot); a top-level channel message that does
    not name the bot (the bot hears every message in a channel it is in, and answers only what was
    said to it — a reply *inside* a thread passes, and the handler decides whether that thread is
    one of the bot's); and a message left empty once the mention is removed.
    """
    if envelope.get("type") != "event_callback" or envelope.get("team_id") != team_id:
        return None
    event = envelope.get("event") or {}
    subtype = event.get("subtype")
    if event.get("type") not in _MESSAGE_TYPES or subtype not in (None, "file_share") or event.get("bot_id"):
        return None
    has_files = subtype == "file_share" or bool(event.get("files"))
    user = event.get("user")
    if not user or user == bot_user_id:
        return None
    # A shared (Slack Connect) channel carries messages from other workspaces' users; their ids are
    # another workspace's, so the subject `team:user` would be wrong. Only this workspace's people.
    if (event.get("user_team") or event.get("team") or team_id) != team_id:
        return None
    channel, ts = event.get("channel"), event.get("ts")
    if not channel or not ts:
        return None
    channel_type = event.get("channel_type")
    raw_text = event.get("text") or ""
    is_mention = event.get("type") == "app_mention" or bool(bot_user_id and f"<@{bot_user_id}" in raw_text)
    thread_ts = event.get("thread_ts") or ts
    in_thread = thread_ts != ts
    if channel_type not in _DIRECT_CHANNEL_TYPES and not is_mention and not in_thread:
        return None
    text = _MENTION.sub(lambda m: "" if bot_user_id and m.group(1) == bot_user_id else m.group(0), raw_text).strip()
    if not text and not has_files:
        return None
    return InboundMessage(
        team_id=team_id,
        channel_id=channel,
        channel_type=channel_type,
        user_id=user,
        ts=ts,
        thread_ts=thread_ts,
        text=text,
        is_mention=is_mention,
        has_files=has_files,
        files=tuple(SlackFile.of(raw) for raw in event.get("files") or () if isinstance(raw, dict)),
    )
