"""Storage of the Slack channel: which Slack thread is which conversation, and which messages were
already seen.

Three tables under the ``slack/`` namespace (ADR 0020). ``threads`` is the channel's one durable fact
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

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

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

SCHEMA = Schema(version=1, tables=[THREADS, THREADS_BY_CONVERSATION, MESSAGES_SEEN])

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

    async def sweep_seen(self, *, older_than: timedelta = SEEN_TTL) -> int:
        """Delete seen-message rows older than ``older_than``; returns how many."""
        cutoff = now_utc() - older_than

        def body(txn: WriteView) -> int:
            doomed = [
                key for key, row in txn.prefix(MESSAGES_SEEN) if row.get("seen_at") is None or row["seen_at"] < cutoff
            ]
            for key in doomed:
                txn.delete(MESSAGES_SEEN, key)
            return len(doomed)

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
