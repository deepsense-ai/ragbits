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
class ThreadKey:
    """One Slack thread, workspace-qualified: the workspace, the channel and the thread's root
    ``ts``. The key a running turn, a stop request and an agent session are matched by — the same
    channel id and ``ts`` in another workspace is another thread."""

    team_id: str
    channel_id: str
    thread_ts: str


@dataclass(frozen=True)
class SlackUser:
    """A Slack person, workspace-qualified — who *triggered* something (a message, a click, a Stop),
    kept apart from the principal a turn executes as."""

    team_id: str
    user_id: str


@dataclass(frozen=True)
class ContextEntity:
    """One thing a person had open when they wrote (``slack#/types/channel_id``,
    ``slack#/types/message_context`` …): Slack's ``type``, its ``value`` (a string, or an object such
    as ``{"channel_id", "message_ts"}``) and the workspace it belongs to."""

    type: str
    value: str | dict
    team_id: str | None

    @property
    def kind(self) -> str:
        """The type without Slack's ``slack#/types/`` prefix — ``channel_id``, ``message_context``."""
        return self.type.rsplit("/", 1)[-1]

    def as_dict(self) -> dict:
        return {"type": self.kind, "value": self.value, "team_id": self.team_id}


@dataclass(frozen=True)
class ViewedContext:
    """What the person was viewing in Slack when the message was sent, most relevant first — read
    off the message's ``app_context`` (Slack sends it once the app subscribes to
    ``app_context_changed`` under ``agent_view``).

    Only this workspace's entities are kept: the configured team is the trust boundary for the location
    a turn is about as much as for the person speaking. It is information for the agent — the
    channel never derives the execution principal, a channel identity or a resource grant from it.
    """

    entities: tuple[ContextEntity, ...]

    @classmethod
    def of(cls, raw: object, *, team_id: str) -> ViewedContext | None:
        """The context in ``raw`` (Slack's ``{"entities": [...]}``), or ``None`` when it names nothing
        of this workspace."""
        if not isinstance(raw, dict):
            return None
        kept = []
        for entity in raw.get("entities") or ():
            if not isinstance(entity, dict) or not isinstance(entity.get("type"), str):
                continue
            value = entity.get("value")
            if not isinstance(value, (str, dict)):
                continue
            entity_team = entity.get("team_id")
            if entity_team is not None and entity_team != team_id:
                continue
            kept.append(ContextEntity(type=entity["type"], value=value, team_id=entity_team))
        return cls(tuple(kept)) if kept else None

    def as_forwarded(self) -> list[dict]:
        """The entities as plain data, for a turn's ``forwardedProps.slack.viewing``."""
        return [entity.as_dict() for entity in self.entities]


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
    #: The message names somebody other than the bot: a thread reply that does is addressed to them.
    mentions_others: bool = False
    #: The message carried files (``subtype=file_share``). ``text`` may be empty then.
    has_files: bool = False
    #: What Slack says about those files; read into the turn where the application takes uploads.
    files: tuple[SlackFile, ...] = ()
    #: What the person was viewing when they wrote (``app_context``) — data, never authority.
    viewing: ViewedContext | None = None

    @property
    def is_direct(self) -> bool:
        """A DM — one-to-one or a group DM: the bot answers here without being named."""
        return self.channel_type in _DIRECT_CHANNEL_TYPES

    @property
    def is_one_to_one(self) -> bool:
        """A DM between this person and the bot alone (``im``) — the only place a person's own
        resources may serve the turn. A group DM (``mpim``) is a shared space, however small."""
        return self.channel_type == "im"

    @property
    def is_group_dm(self) -> bool:
        return self.channel_type == "mpim"

    @property
    def thread_key(self) -> ThreadKey:
        return ThreadKey(self.team_id, self.channel_id, self.thread_ts)

    @property
    def sender(self) -> SlackUser:
        return SlackUser(self.team_id, self.user_id)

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
        mentions_others=any(m.group(1) != bot_user_id for m in _MENTION.finditer(raw_text)),
        has_files=has_files,
        files=tuple(SlackFile.of(raw) for raw in event.get("files") or () if isinstance(raw, dict)),
        viewing=ViewedContext.of(event.get("app_context") or event.get("context"), team_id=team_id),
    )


# --- agent-session events ---------------------------------------------------------------------------

#: The agent-session events the channel reads, beside the message events — what the manifest
#: subscribes to for the native agent experience.
SESSION_STOPPED = "agent_session_stopped"
SESSION_TITLE_CHANGED = "agent_session_title_changed"
HOME_OPENED = "app_home_opened"
CONTEXT_CHANGED = "app_context_changed"


@dataclass(frozen=True)
class SessionStopped:
    """A person clicked the native Stop on an agent session (``agent_session_stopped``).

    ``streaming_ts`` are the bot's streams Slack already stopped in response — appending to one of
    them now fails — and it is empty when no stream was open: the click still means stop the work.
    ``event_id`` is the envelope's, the retry-guard key."""

    thread: ThreadKey
    by: SlackUser
    streaming_ts: tuple[str, ...]
    event_id: str | None


@dataclass(frozen=True)
class SessionTitleChanged:
    """A person renamed an agent session (``agent_session_title_changed``); ``previous`` is ``None``
    when it had no title."""

    thread: ThreadKey
    by: SlackUser
    title: str
    previous: str | None
    event_id: str | None


@dataclass(frozen=True)
class MessagesTabOpened:
    """A person opened the app's Messages tab — the agent DM (``app_home_opened``,
    ``tab="messages"``): where suggested prompts are set, at the top of the tab."""

    team_id: str
    user: SlackUser
    channel_id: str
    viewing: ViewedContext | None
    event_id: str | None


@dataclass(frozen=True)
class HomeTabOpened:
    """A person opened the app's Home tab (``app_home_opened``, ``tab="home"``): where the channel
    publishes what it can do for them (``home.py``)."""

    team_id: str
    user: SlackUser
    event_id: str | None


SessionEvent = SessionStopped | SessionTitleChanged | MessagesTabOpened | HomeTabOpened


def session_event(envelope: dict, *, team_id: str) -> SessionEvent | None:
    """The agent-session event in an ``event_callback`` envelope, or ``None`` — for anything else,
    another workspace (the envelope's ``team_id`` is the boundary, as for a message), a Home tab
    opened rather than the Messages tab, or an event missing the location it is about.

    ``app_context_changed`` is not one: it names no person or thread, and the context it carries
    arrives again on the next message (``InboundMessage.viewing``), which is where a turn reads it.
    """
    if envelope.get("type") != "event_callback" or envelope.get("team_id") != team_id:
        return None
    event = envelope.get("event") or {}
    if not isinstance(event, dict):
        return None
    kind, event_id = event.get("type"), envelope.get("event_id")
    event_id = str(event_id) if event_id else None
    channel, user = event.get("channel"), event.get("user")
    if not isinstance(channel, str) or not channel or not isinstance(user, str) or not user:
        return None
    by = SlackUser(team_id, user)
    if kind == HOME_OPENED and event.get("tab") == "home":
        return HomeTabOpened(team_id=team_id, user=by, event_id=event_id)
    if kind == HOME_OPENED:
        if event.get("tab") != "messages":
            return None
        return MessagesTabOpened(
            team_id=team_id,
            user=by,
            channel_id=channel,
            viewing=ViewedContext.of(event.get("context"), team_id=team_id),
            event_id=event_id,
        )
    thread_ts = event.get("thread_ts")
    if not isinstance(thread_ts, str) or not thread_ts:
        return None
    thread = ThreadKey(team_id, channel, thread_ts)
    if kind == SESSION_STOPPED:
        streams = event.get("streaming_message_ts") or ()
        return SessionStopped(
            thread=thread,
            by=by,
            streaming_ts=tuple(ts for ts in streams if isinstance(ts, str)) if isinstance(streams, list) else (),
            event_id=event_id,
        )
    if kind == SESSION_TITLE_CHANGED:
        title = event.get("title")
        if not isinstance(title, str):
            return None
        previous = event.get("previous_title")
        return SessionTitleChanged(
            thread=thread,
            by=by,
            title=title,
            previous=previous if isinstance(previous, str) else None,
            event_id=event_id,
        )
    return None
