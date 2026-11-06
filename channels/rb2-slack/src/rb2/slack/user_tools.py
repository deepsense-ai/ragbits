"""The agent's Slack tools: Slack searched and read as the person who connected it (ADR 0177).

Registered on the Slack connection (``conns.tools("slack")`` — ``declare_connection`` does it), so
the connections extension builds them per turn from the person's own user token: a person who has
not connected Slack has none of these tools, and one who has sees through them exactly what they
can see in Slack — their channels, private ones included, their DMs and group DMs — and nothing
else. No bot needs inviting anywhere.

Read-only by design. Nothing here posts, reacts or uploads: the tool contract has no confirmation
step a tool could ask for (``rb2.core.tools``), and a tool that writes as a person without asking
them first is not one to ship.

Every tool answers the model with compact text, never raises for a Slack refusal: a missing scope,
a conversation the person is not in, a rate limit or a revoked token each become one sentence the
model can act on (:func:`_slack_answer`). The token stays inside :class:`~rb2.slack.web_api.SlackWebApi`.
"""

from __future__ import annotations

import asyncio
import functools
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

from rb2.core.tools import annotate_tool

from .web_api import SlackCallError, SlackWebApi

#: The widest window ``channel_messages`` reads in one call, in days.
MAX_DATE_RANGE_DAYS = 31
#: The most messages one history or thread read returns; the newest are kept.
MAX_MESSAGES = 200
#: The most matches ``slack__search_messages`` returns.
MAX_SEARCH_RESULTS = 50
#: The largest file ``slack__read_file`` downloads, and the most of its text it returns.
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_FILE_CHARS = 40_000
#: Pagination: one page, and a ceiling on how many a listing walks.
_PAGE = 200
_MAX_PAGES = 25
#: Concurrent ``users.info`` lookups while naming authors.
_NAME_LOOKUPS = 8

_CONVERSATION_ID_RE = re.compile(r"^[CDG][A-Z0-9]{8,}$")
_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{8,}$")
_ARCHIVES_RE = re.compile(r"/archives/(?P<channel>[A-Z0-9]+)/p(?P<ts>\d+)")
_USER_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")
_CHANNEL_MENTION_RE = re.compile(r"<#([CG][A-Z0-9]+)(?:\|([^>]*))?>")
_LINK_RE = re.compile(r"<(https?://[^|>]+)\|([^>]+)>")
_SKIPPED_SUBTYPES = frozenset({"channel_join", "channel_leave", "channel_purpose", "channel_topic"})
_TEXT_MIME_EXACT = frozenset(
    {
        "application/json",
        "application/x-ndjson",
        "application/xml",
        "application/x-yaml",
        "application/yaml",
        "application/toml",
        "application/javascript",
        "application/csv",
    }
)
_PERMALINK_MICROS = 6


#: Every Slack tool reads, as the person, from a third party: tool annotations (ADR 0241).
_READS = functools.partial(annotate_tool, read_only=True, destructive=False, open_world=True)


def _slack_answer(method: Callable[..., Awaitable[str]]) -> Callable[..., Awaitable[str]]:
    """Turn a Slack refusal inside a tool into a sentence for the model rather than an exception
    (which the tool guard would reduce to its type name). ``functools.wraps`` keeps the signature,
    docstring and hints the tool's schema is derived from."""

    @functools.wraps(method)
    async def run(self: SlackUserTools, *args: Any, **kwargs: Any) -> str:
        try:
            return await method(self, *args, **kwargs)
        except SlackCallError as exc:
            return _explain(exc)

    return run


def _explain(exc: SlackCallError) -> str:
    code = exc.code
    if code == "missing_scope":
        needed = f" (`{exc.needed}`)" if exc.needed else ""
        return (
            f"Slack refused {exc.method}: the Slack connection was granted without the permission this needs"
            f"{needed}. The person can reconnect Slack in the connections panel once the app asks for it."
        )
    if code in {"not_in_channel", "channel_not_found", "thread_not_found", "message_not_found"}:
        return "Slack says that conversation or message does not exist, or the person is not a member of it."
    if code in {"file_not_found", "file_deleted"}:
        return "Slack says that file does not exist, was deleted, or is not visible to the person."
    if code in {"user_not_found", "users_not_found"}:
        return "Slack knows no such user in this workspace."
    if code == "ratelimited":
        wait = f" for about {int(exc.retry_after)} seconds" if exc.retry_after else ""
        return f"Slack is rate-limiting these requests; wait{wait} before trying again, and ask for less at once."
    if code in {"invalid_auth", "token_revoked", "token_expired", "not_authed", "account_inactive"}:
        return "The Slack connection is no longer valid. Ask the person to reconnect Slack in the connections panel."
    if code == "network" or code.startswith("http_5"):
        return "Slack could not be reached just now; try again in a moment."
    return f"Slack refused {exc.method} ({code})."


class SlackUserTools:
    """Slack, searched and read as the person who connected it.

    Built per turn from the person's user token (the credential the Slack connection resolves).
    Names and conversations looked up during the turn are kept on the instance, so a turn that reads
    three threads asks Slack who each author is once.
    """

    def __init__(self, access_token: str) -> None:
        self._api = SlackWebApi(access_token)
        self._names: dict[str, str] = {}
        self._conversations: list[dict[str, Any]] | None = None
        self._lookups = asyncio.Semaphore(_NAME_LOOKUPS)

    # --- the tools -----------------------------------------------------------------------------

    @_READS(title="Search Slack messages")
    @_slack_answer
    async def search_messages(self, query: str, count: int = 20) -> str:
        """Search Slack messages across every conversation the person can see, newest first.

        Use it when the channel is not known. Slack's search modifiers work in the query
        (``in:#channel``, ``from:@name``, ``before:2026-01-31``, ``after:2026-01-01``, ``has:link``).
        Each match shows its conversation, author, time, text and a link that ``slack__read_message_link``
        opens with its whole thread.

        Args:
            query: What to search for, with any Slack search modifiers.
            count: How many matches to return (at most 50).
        """
        if not query.strip():
            return "Give a search query."
        payload = await self._api.call(
            "search.messages",
            query=query,
            sort="timestamp",
            sort_dir="desc",
            count=max(1, min(count, MAX_SEARCH_RESULTS)),
        )
        matches = (payload.get("messages") or {}).get("matches") or []
        if not matches:
            return f"No Slack messages match {query!r}."
        lines = [f"{len(matches)} Slack messages matching {query!r}, newest first:"]
        for match in matches:
            channel = match.get("channel") or {}
            where = await self._conversation_label(channel.get("id", ""), channel)
            author = await self._author(match)
            text = await self._render(match.get("text", ""))
            line = f"[{_when(match.get('ts'))}] {where} — {author}: {text}"
            if permalink := match.get("permalink"):
                line += f"\n  link: {permalink}"
            lines.append(line)
        return "\n".join(lines)

    @_READS(title="List Slack channels")
    @_slack_answer
    async def list_channels(self) -> str:
        """List the Slack conversations the person is a member of: channels (with topic and member
        count), direct messages and group DMs.

        The names it shows — ``#channel``, ``@handle`` for a DM, ``@a, @b`` for a group DM — or the
        conversation ids are what the other Slack tools take as ``channel``.
        """
        conversations = await self._member_conversations()
        if not conversations:
            return "The person is not a member of any Slack conversation."
        channels, dms, groups = [], [], []
        for conv in conversations:
            label = await self._conversation_label(conv["id"], conv)
            if conv.get("is_im"):
                dms.append(f"- {label} (id {conv['id']})")
            elif conv.get("is_mpim"):
                groups.append(f"- {label} (id {conv['id']})")
            else:
                kind = "private" if conv.get("is_private") else "public"
                line = f"- {label} ({kind}, {conv.get('num_members', '?')} members, id {conv['id']})"
                if topic := ((conv.get("topic") or {}).get("value") or "").strip():
                    line += f" — {topic}"
                channels.append(line)
        lines = [f"{len(conversations)} Slack conversations:"]
        for heading, rows in (("Channels", channels), ("Direct messages", dms), ("Group DMs", groups)):
            if rows:
                lines.append(f"{heading}:")
                lines.extend(rows)
        return "\n".join(lines)

    @_READS(title="List channel members")
    @_slack_answer
    async def channel_members(self, channel: str) -> str:
        """List who is in a Slack channel or group DM.

        Args:
            channel: A conversation id (``C…``/``G…``) or a name from ``slack__list_channels`` (``#channel``).
        """
        conv_id = await self._conversation_id(channel)
        if conv_id is None:
            return _not_found(channel)
        members: list[str] = []
        async for member in self._pages("conversations.members", "members", channel=conv_id):
            members.append(str(member))
        if not members:
            return f"Nobody is listed in {channel}."
        names = sorted(await asyncio.gather(*(self._name(member) for member in members)))
        return f"{len(names)} members of {channel}:\n" + "\n".join(f"- {name}" for name in names)

    @_READS(title="Read channel messages")
    @_slack_answer
    async def channel_messages(self, channel: str, oldest: str, latest: str) -> str:
        """Read the messages of one Slack conversation between two dates, oldest first.

        Each message shows its author, time and text; ``[thread: N replies, ts=…]`` marks a thread
        (read it with ``slack__thread_replies``) and ``[file: … id=F…]`` a shared file (``slack__read_file``).

        Args:
            channel: A conversation id or a name from ``slack__list_channels``: ``#channel``, ``@handle`` (DM)
                or ``@a, @b`` (group DM).
            oldest: The first day to read, inclusive, as an ISO date (``2026-01-15``).
            latest: The last day to read, inclusive, as an ISO date — at most 31 days after ``oldest``.
        """
        try:
            start = datetime.fromisoformat(oldest).replace(tzinfo=timezone.utc)
            end = datetime.fromisoformat(latest).replace(tzinfo=timezone.utc)
        except ValueError:
            return "Give oldest and latest as ISO dates, e.g. 2026-01-15."
        days = (end - start).days
        if days < 0:
            return "oldest must not be after latest."
        if days > MAX_DATE_RANGE_DAYS:
            return f"That is {days} days; read at most {MAX_DATE_RANGE_DAYS} at once and split the rest."
        conv_id = await self._conversation_id(channel)
        if conv_id is None:
            return _not_found(channel)
        messages: list[dict[str, Any]] = []
        async for message in self._pages(
            "conversations.history",
            "messages",
            channel=conv_id,
            oldest=f"{start.timestamp():.6f}",
            latest=f"{(end + timedelta(days=1)).timestamp():.6f}",
            inclusive=True,
        ):
            if message.get("subtype") not in _SKIPPED_SUBTYPES:
                messages.append(message)
            if len(messages) >= MAX_MESSAGES:
                break
        if not messages:
            return f"No messages in {channel} between {oldest} and {latest}."
        messages.sort(key=lambda message: float(message.get("ts") or 0))
        header = f"{len(messages)} messages in {channel} ({oldest} to {latest})"
        if len(messages) >= MAX_MESSAGES:
            header += f" — the newest {MAX_MESSAGES}; narrow the dates for the rest"
        return header + ":\n" + "\n".join([await self._message_line(message) for message in messages])

    @_READS(title="Read thread replies")
    @_slack_answer
    async def thread_replies(self, channel: str, thread_ts: str) -> str:
        """Read one Slack thread: its first message and every reply.

        Args:
            channel: The conversation the thread is in — an id or a name from ``slack__list_channels``.
            thread_ts: The thread's ``ts``, from a ``[thread: N replies, ts=…]`` marker.
        """
        conv_id = await self._conversation_id(channel)
        if conv_id is None:
            return _not_found(channel)
        return await self._thread(conv_id, thread_ts, label=channel)

    @_READS(title="Read message link")
    @_slack_answer
    async def read_message_link(self, link: str) -> str:
        """Read the Slack message a link points to, with its whole thread.

        Use it whenever a Slack message link appears (``https://<workspace>.slack.com/archives/C…/p…``),
        pasted by the person or returned by ``slack__search_messages``; no channel lookup is needed.

        Args:
            link: The message's Slack link (Slack's *Copy link*).
        """
        parsed = _parse_permalink(link)
        if parsed is None:
            return "That is not a Slack message link (expected https://<workspace>.slack.com/archives/<id>/p<digits>)."
        conv_id, ts = parsed
        return await self._thread(conv_id, ts, label=await self._conversation_label(conv_id))

    @_READS(title="Find Slack users")
    @_slack_answer
    async def find_users(self, query: str) -> str:
        """Find people in the Slack workspace by name, handle or e-mail address.

        Args:
            query: Part of a name or handle, or a full e-mail address.
        """
        needle = query.strip().lower().lstrip("@")
        if not needle:
            return "Give a name, handle or e-mail address."
        if "@" in needle and "." in needle.split("@", 1)[1]:
            payload = await self._api.call("users.lookupByEmail", email=query.strip())
            return "1 match:\n" + _user_line(payload.get("user") or {})
        found: list[dict[str, Any]] = []
        async for user in self._pages("users.list", "members"):
            if user.get("deleted") or user.get("is_bot") or user.get("id") == "USLACKBOT":
                continue
            profile = user.get("profile") or {}
            haystack = " ".join(
                str(value).lower()
                for value in (
                    user.get("name"),
                    user.get("real_name"),
                    profile.get("display_name"),
                    profile.get("real_name"),
                    profile.get("email"),
                )
                if value
            )
            if needle in haystack:
                found.append(user)
                if len(found) >= 20:  # noqa: PLR2004
                    break
        if not found:
            return f"Nobody in the workspace matches {query!r}."
        return f"{len(found)} matches:\n" + "\n".join(_user_line(user) for user in found)

    @_READS(title="Read Slack file")
    @_slack_answer
    async def read_file(self, file_id: str) -> str:
        """Read the text of a file shared in Slack, by the ``id=F…`` a message listing shows.

        Text, Markdown, CSV, JSON, YAML, XML and code files are read; PDFs, images and Office
        documents are not.

        Args:
            file_id: The Slack file id (``F…``).
        """
        payload = await self._api.call("files.info", file=file_id.strip())
        info = payload.get("file") or {}
        name = str(info.get("name") or file_id)
        mime = str(info.get("mimetype") or "")
        if not (mime.startswith("text/") or mime in _TEXT_MIME_EXACT):
            return f"{name} is {mime or 'of an unknown type'}; only text and code files can be read from Slack."
        size = int(info.get("size") or 0)
        if size > MAX_FILE_BYTES:
            return f"{name} is {size // 1024} KB, too large to read here (the limit is {MAX_FILE_BYTES // 1024} KB)."
        url = str(info.get("url_private_download") or info.get("url_private") or "")
        if not url:
            return f"Slack gave no download link for {name}."
        data = await self._api.download(url, max_bytes=MAX_FILE_BYTES)
        if data is None:
            return f"{name} could not be downloaded from Slack (does the connection carry files:read?)."
        text = data.decode("utf-8", errors="replace")
        if not text.strip():
            return f"{name} is empty."
        clipped = len(text) > MAX_FILE_CHARS
        body = text[:MAX_FILE_CHARS]
        return f"{name} ({mime}):\n{body}" + (f"\n[… truncated at {MAX_FILE_CHARS} characters]" if clipped else "")

    # --- Slack, read -----------------------------------------------------------------------------

    async def _thread(self, conv_id: str, ts: str, *, label: str) -> str:
        messages: list[dict[str, Any]] = []
        async for message in self._pages("conversations.replies", "messages", channel=conv_id, ts=ts):
            messages.append(message)
            if len(messages) >= MAX_MESSAGES:
                break
        if not messages:
            return f"No messages found for {ts} in {label}; it may have been deleted."
        lines = [f"Thread in {label} ({len(messages)} messages):"]
        lines.extend([await self._message_line(message, thread_markers=False) for message in messages])
        return "\n".join(lines)

    async def _pages(self, method: str, key: str, **params: Any):
        """Every item under ``key`` across Slack's cursor pages, up to ``_MAX_PAGES`` pages."""
        cursor: str | None = None
        for _ in range(_MAX_PAGES):
            payload = await self._api.call(method, limit=_PAGE, cursor=cursor, **params)
            for item in payload.get(key) or []:
                yield item
            cursor = (payload.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                return

    async def _member_conversations(self) -> list[dict[str, Any]]:
        if self._conversations is None:
            self._conversations = [
                conv
                async for conv in self._pages(
                    "users.conversations",
                    "channels",
                    types="public_channel,private_channel,mpim,im",
                    exclude_archived=True,
                )
                if conv.get("id")
            ]
        return self._conversations

    async def _conversation_id(self, channel: str) -> str | None:
        """A conversation id for what the model passed: an id as is, else a name from the person's
        own conversations — ``#name`` among channels, ``@handle`` among DMs, ``@a, @b`` among group DMs."""
        wanted = channel.strip()
        if _CONVERSATION_ID_RE.match(wanted):
            return wanted
        if not wanted:
            return None
        conversations = await self._member_conversations()
        labelled = [(await self._conversation_label(c["id"], c), str(c["id"])) for c in conversations]
        # The exact label first, so `@bob` (a DM) and `#bob` (a channel) never shadow each other;
        # then the bare name, the way a person types it.
        for label, conv_id in labelled:
            if label.lower() == wanted.lower():
                return conv_id
        bare = wanted.lower().lstrip("#@")
        for label, conv_id in labelled:
            if label.lower().lstrip("#@") == bare:
                return conv_id
        return None

    async def _conversation_label(self, conv_id: str, conv: dict[str, Any] | None = None) -> str:
        """``#name`` for a channel, ``@handle`` for a DM, ``@a, @b`` for a group DM, else the id."""
        if conv is None:
            conv = next((c for c in await self._member_conversations() if c.get("id") == conv_id), None) or {}
        if conv.get("is_im") or (conv.get("user") and not conv.get("name")):
            return "@" + await self._name(str(conv.get("user") or ""), handle=True) if conv.get("user") else conv_id
        name = str(conv.get("name") or "")
        if conv.get("is_mpim") and name.startswith("mpdm-"):
            handles = re.sub(r"-\d+$", "", name.removeprefix("mpdm-")).split("--")
            return ", ".join(f"@{handle}" for handle in handles if handle)
        if name and _USER_ID_RE.match(name):  # search results name a DM by the other person's id
            return "@" + await self._name(name, handle=True)
        return f"#{name}" if name else conv_id

    async def _message_line(self, message: dict[str, Any], *, thread_markers: bool = True) -> str:
        author, text = await self._author(message), await self._render(message.get("text", ""))
        line = f"[{_when(message.get('ts'))}] {author}: {text}"
        if reactions := message.get("reactions"):
            line += "  " + " ".join(f":{r.get('name')}: {r.get('count', 0)}" for r in reactions)
        if thread_markers and int(message.get("reply_count") or 0) > 0:
            line += f"  [thread: {message['reply_count']} replies, ts={message.get('ts')}]"
        for file in message.get("files") or []:
            if file.get("id"):
                kind = file.get("mimetype") or "unknown"
                line += f"\n    [file: {file.get('name') or 'file'} ({kind}) id={file['id']}]"
        return line

    async def _author(self, message: dict[str, Any]) -> str:
        if user := message.get("user"):
            return await self._name(str(user))
        return str(message.get("username") or (message.get("bot_profile") or {}).get("name") or "unknown")

    async def _render(self, text: str) -> str:
        """Slack markup made readable: ``<@U…>`` → ``@name``, ``<#C…|name>`` → ``#name``,
        ``<url|label>`` → ``label (url)``."""
        ids = set(_USER_MENTION_RE.findall(text))
        if ids:
            await asyncio.gather(*(self._name(user_id) for user_id in ids))
        text = _USER_MENTION_RE.sub(lambda m: "@" + self._names.get(m.group(1), m.group(1)), text)
        text = _CHANNEL_MENTION_RE.sub(lambda m: "#" + (m.group(2) or m.group(1)), text)
        return _LINK_RE.sub(lambda m: f"{m.group(2)} ({m.group(1)})", text)

    async def _name(self, user_id: str, *, handle: bool = False) -> str:
        """The person's display name (``handle`` — their username), looked up once per turn. A
        lookup Slack refuses names them by their id rather than failing the tool."""
        key = f"@{user_id}" if handle else user_id
        if key in self._names:
            return self._names[key]
        async with self._lookups:
            try:
                payload = await self._api.call("users.info", user=user_id)
            except SlackCallError as exc:
                if exc.code in {"ratelimited", "missing_scope", "invalid_auth", "token_revoked"}:
                    raise
                payload = {}
        user = payload.get("user") or {}
        profile = user.get("profile") or {}
        display = str(profile.get("display_name") or user.get("real_name") or user.get("name") or user_id)
        self._names[user_id] = display
        self._names[f"@{user_id}"] = str(user.get("name") or display)
        return self._names[key]


def _parse_permalink(link: str) -> tuple[str, str] | None:
    """``(conversation id, thread root ts)`` from a Slack permalink: a reply's link carries its
    thread's root in ``thread_ts``; otherwise ``p<digits>`` is the message itself."""
    parsed = urlparse(link.strip())
    match = _ARCHIVES_RE.search(parsed.path)
    if not match or not (parsed.hostname or "").endswith("slack.com"):
        return None
    thread_ts = (parse_qs(parsed.query).get("thread_ts") or [""])[0]
    if thread_ts:
        return match.group("channel"), thread_ts
    raw = match.group("ts")
    if len(raw) <= _PERMALINK_MICROS:
        return None
    return match.group("channel"), f"{raw[:-_PERMALINK_MICROS]}.{raw[-_PERMALINK_MICROS:]}"


def _when(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(ts or "?")


def _user_line(user: dict[str, Any]) -> str:
    profile = user.get("profile") or {}
    parts = [str(profile.get("real_name") or user.get("real_name") or user.get("name") or user.get("id"))]
    if user.get("name"):
        parts.append(f"@{user['name']}")
    if title := profile.get("title"):
        parts.append(str(title))
    if email := profile.get("email"):
        parts.append(str(email))
    return f"- {' · '.join(parts)} (id {user.get('id')})"


def _not_found(channel: str) -> str:
    return f"{channel!r} is not among the person's Slack conversations; slack__list_channels shows the names that work."
