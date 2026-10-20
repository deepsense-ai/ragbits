"""Storage of the Slack channel: which Slack thread is which conversation, and which messages were
already seen.

Its tables live under the ``slack/`` namespace (ADR 0020). ``threads`` is the channel's one durable fact
— a Slack thread *is* a ragbits conversation, owned by whoever started it — and it replicates like a
conversation does. Its key is not tenant-led (Slack names a thread by workspace, channel and
timestamp), so the row carries ``tenant_id`` in its value, which is what the aggregate resolves a
row's scope from, and every writer names ``Context(tenant, conversation_id)`` so the envelope does
too (ADR 0033). ``threads_by_conversation`` is the index the erase hooks reach a thread through
(ADR 0041), and ``messages_seen`` is the retry guard: Slack redelivers a message it was not answered
about within three seconds, and one ``@mention`` in a channel arrives as *two* events
(``app_mention`` and ``message``), so the key is the message — ``(team, channel, ts)`` — never the
event id. Neither index nor guard replicates; both are rebuilt or irrelevant on another instance.
"""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal

from rb2.core.events import new_id
from rb2.ext.channel import new_id

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id``, the
#: storage module handle, the channel id a turn is stamped with, and the identity provider name a
#: Slack subject is linked under all read it from here.
EXTENSION_ID = "slack"
SLACK = ModuleHandle(EXTENSION_ID)

# -> {conversation_id, tenant_id, owner_user_id, created_at}
# One row per Slack thread the bot has answered in. `tenant_id` rides in the value because the key
# cannot lead with it (see the module docstring); `owner_user_id` is who started the thread — the
# conversation's owner — and is what a later participant's write share is granted on behalf of.
THREADS = SLACK.table("threads", key=("team_id", "channel_id", "thread_ts"))
# (index) -> {team_id, channel_id, thread_ts} — how an erase finds the thread of a conversation.
THREADS_BY_CONVERSATION = SLACK.table("threads_by_conversation", key=("tenant_id", "conversation_id"), replicate=False)
# -> {seen_at} — the message-level retry guard, swept after a day.
MESSAGES_SEEN = SLACK.table("messages_seen", key=("team_id", "channel_id", "ts"), replicate=False)

# -> {seen_at} — the event-level retry guard the listeners are handed events through (ADR 0178):
# a listener hears every event once, so its key is Slack's event id; swept with `messages_seen`.
EVENTS_SEEN = SLACK.table("events_seen", key=("team_id", "event_id"), replicate=False)
# -> {kind, team_id, channel_id, channel_type, thread_ts, slack_user, tenant_id, user_id,
#     conversation_id, user_text, data, expires_at}
# What a button the channel posted stands for, behind the opaque token in its value (ADR 0178): a
# turn waiting for its tool to be confirmed, memories waiting to be accepted. Claimed once — read and
# deleted in one transaction, so two clicks (or two instances over a shared store) cannot both act —
# and swept once expired. Does not replicate: a button outliving its instance's file just expires.
PENDING = SLACK.table("pending", key=("token",), replicate=False)
# -> {access_token, refresh_token, expires_at, seed} — the rotating bot token of one workspace
# (`tokens.RotatingBotToken`, ADR 0178): written compare-and-swap on the refresh token, encrypted
# when the provider has a key. Per instance: a fresh instance seeds it from its configuration.
BOT_TOKENS = SLACK.table("bot_tokens", key=("team_id",), replicate=False)

SCHEMA = Schema(version=1, tables=[THREADS, THREADS_BY_CONVERSATION, MESSAGES_SEEN, EVENTS_SEEN, PENDING, BOT_TOKENS])

#: How long a seen-message row is kept. Slack retries within minutes; a day is generous.
SEEN_TTL = timedelta(days=1)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Thread:
    """One Slack thread the channel knows: where it is on Slack, and which conversation it is here."""

    team_id: str
    channel_id: str
    thread_ts: str
    conversation_id: str
    tenant_id: str
    owner_user_id: str


@dataclass(frozen=True)
class Pending:
    """What one of the channel's buttons stands for: who may click it (``slack_user``, and the
    principal they were — ``tenant_id``/``user_id``), where it was offered, the conversation and the
    asker's own words, and what the click acts on (``data``: the interrupt ids, or the memories)."""

    kind: str
    team_id: str
    channel_id: str
    channel_type: str | None
    thread_ts: str
    slack_user: str
    tenant_id: str
    user_id: str
    conversation_id: str
    user_text: str
    data: dict = field(default_factory=dict)


#: A claim on a button someone else was offered — nothing is spent.
NOT_YOURS = "not_yours"


def _thread(key: tuple, row: dict) -> Thread:
    return Thread(
        team_id=key[0],
        channel_id=key[1],
        thread_ts=key[2],
        conversation_id=row["conversation_id"],
        tenant_id=row["tenant_id"],
        owner_user_id=row["owner_user_id"],
    )


class ThreadStore:
    """The channel's reads and writes. Every public coroutine is one transaction on a worker thread;
    nothing here awaits inside a view (CLAUDE.md's rule), so the Slack I/O around these calls never
    holds the process's one writer."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def first_sight(self, team_id: str, channel_id: str, ts: str) -> bool:
        """Record a message as seen; ``True`` the first time, ``False`` on a redelivery or the second
        event of one mention. Check and put in one transaction, so two concurrent deliveries cannot
        both be first."""

        def body(txn: WriteView) -> bool:
            key = (team_id, channel_id, ts)
            if txn.get(MESSAGES_SEEN, key) is not None:
                return False
            txn.put(MESSAGES_SEEN, key, {"seen_at": now_utc()})
            return True

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def first_event(self, team_id: str, event_id: str) -> bool:
        """Record an event id as seen; ``True`` the first time — the listeners' retry guard."""

        def body(txn: WriteView) -> bool:
            key = (team_id, event_id)
            if txn.get(EVENTS_SEEN, key) is not None:
                return False
            txn.put(EVENTS_SEEN, key, {"seen_at": now_utc()})
            return True

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def get_thread(self, team_id: str, channel_id: str, thread_ts: str) -> Thread | None:
        key = (team_id, channel_id, thread_ts)
        row = await self.db.aread(lambda view: view.get(THREADS, key))
        return _thread(key, row) if row is not None else None

    async def get_or_create_thread(
        self,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        *,
        tenant_id: str,
        owner_user_id: str,
        conversation_id: str | None = None,
    ) -> tuple[Thread, bool]:
        """The conversation behind a Slack thread, created on first sight with ``owner_user_id`` as
        the conversation's owner. Re-checked inside the transaction: two people replying in a new
        thread at once must end up in one conversation, not two. Returns ``(thread, created)``."""
        key = (team_id, channel_id, thread_ts)
        new_conversation = conversation_id or new_id()

        def body(txn: WriteView) -> tuple[Thread, bool]:
            existing = txn.get(THREADS, key)
            if existing is not None:
                return _thread(key, existing), False
            row = {
                "conversation_id": new_conversation,
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "created_at": now_utc(),
            }
            txn.put(THREADS, key, row)
            txn.put(
                THREADS_BY_CONVERSATION,
                (tenant_id, new_conversation),
                {"team_id": team_id, "channel_id": channel_id, "thread_ts": thread_ts},
            )
            return _thread(key, row), True

        return await self.db.awrite(body, SLACK.module_id, replicate=Context(tenant_id, new_conversation))

    async def put_pending(self, pending: Pending, *, ttl: timedelta) -> str:
        """Keep what a button stands for; returns the opaque token its value carries."""
        token = secrets.token_urlsafe(24)
        row = {**asdict(pending), "expires_at": now_utc() + ttl}
        await self.db.awrite(lambda txn: txn.put(PENDING, (token,), row), SLACK.module_id, replicate=False)
        return token

    async def claim_pending(self, token: str, *, kind: str, slack_user: str) -> Pending | Literal["not_yours"] | None:
        """Claim the button ``token`` stands for, once: the :class:`Pending` the first time its own
        person clicks, ``NOT_YOURS`` (and nothing spent) for anyone else, ``None`` when it is unknown,
        expired, already claimed or of another kind."""

        def body(txn: WriteView) -> Pending | Literal["not_yours"] | None:
            row = txn.get(PENDING, (token,))
            if row is None or row.get("kind") != kind:
                return None
            if row["expires_at"] <= now_utc():
                txn.delete(PENDING, (token,))
                return None
            if row["slack_user"] != slack_user:
                return NOT_YOURS
            txn.delete(PENDING, (token,))
            return Pending(**{name: value for name, value in row.items() if name != "expires_at"})

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def sweep_pending(self) -> int:
        """Delete expired buttons' rows; returns how many."""
        now = now_utc()

        def body(txn: WriteView) -> int:
            doomed = [key for key, row in txn.prefix(PENDING) if row["expires_at"] <= now]
            for key in doomed:
                txn.delete(PENDING, key)
            return len(doomed)

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def sweep_seen(self, *, older_than: timedelta = SEEN_TTL) -> int:
        """Delete seen-message and seen-event rows older than ``older_than``; returns how many."""
        cutoff = now_utc() - older_than

        def body(txn: WriteView) -> int:
            swept = 0
            for table in (MESSAGES_SEEN, EVENTS_SEEN):
                doomed = [
                    key for key, row in txn.prefix(table) if row.get("seen_at") is None or row["seen_at"] < cutoff
                ]
                for key in doomed:
                    txn.delete(table, key)
                swept += len(doomed)
            return swept

        return await self.db.awrite(body, SLACK.module_id, replicate=False)


# --- the erase hooks (ADR 0041) -------------------------------------------------------------------


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """The extension's ``on_erase`` hook: the thread mapping dies with its conversation. The next
    message in that Slack thread starts a fresh conversation — deliberately, because the erased one
    is gone on both sides (ADR 0041) and must not be silently continued under a new id."""
    counts = {THREADS.name: 0, THREADS_BY_CONVERSATION.name: 0}
    index = view.get(THREADS_BY_CONVERSATION, (tenant_id, conversation_id))
    if index is not None:
        if view.delete(THREADS, (index["team_id"], index["channel_id"], index["thread_ts"])):
            counts[THREADS.name] += 1
        view.delete(THREADS_BY_CONVERSATION, (tenant_id, conversation_id))
        counts[THREADS_BY_CONVERSATION.name] += 1
    return counts


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every thread mapping of one tenant, reached through
    the tenant-led index *before* that index is swept — ``threads`` itself is keyed by Slack's names
    and a tenant-prefix delete on it would miss every row."""
    counts = {THREADS.name: 0}
    for _key, index in view.prefix(THREADS_BY_CONVERSATION, tenant_id):
        if view.delete(THREADS, (index["team_id"], index["channel_id"], index["thread_ts"])):
            counts[THREADS.name] += 1
    counts[THREADS_BY_CONVERSATION.name] = view.delete_prefix(THREADS_BY_CONVERSATION, tenant_id)
    return counts
