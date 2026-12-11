"""Storage of the Slack channel: which Slack thread is which conversation, which shared locations an
administrator enabled, and which messages were already seen.

Its tables live under the ``slack/`` namespace. ``threads`` is the channel's one durable fact
— a Slack thread *is* a ragbits conversation, owned by whoever started it — and it replicates like a
conversation does. Its key is not tenant-led (Slack names a thread by workspace, channel and
timestamp), so the row carries ``tenant_id`` in its value, which is what the aggregate resolves a
row's scope from, and every writer names ``Context(tenant, conversation_id)`` so the envelope does
too. ``threads_by_conversation`` is the index the erase hooks reach a thread through,
and ``messages_seen`` is the retry guard: Slack redelivers a message it was not answered
about within three seconds, and one ``@mention`` in a channel arrives as *two* events
(``app_mention`` and ``message``), so the key is the message — ``(team, channel, ts)`` — never the
event id. Neither index nor guard replicates; both are rebuilt or irrelevant on another instance.

``locations`` is the channel's administration: one row per Slack channel or group
DM an administrator enabled, naming the service account the identity contributor assigned it to
and the one tenant it was bound to. Whether the location is admitted *now* is not this row's answer —
the identity seam's is (a disabled location resolves as ``Rejected``); the row says the location was
deliberately enabled here and by whom. ``location_requests`` is where the bot was asked and could not
answer — what the console offers an administrator to enable — kept per instance and swept.
"""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from rb2.db import Context, Database, ModuleHandle, Schema, WriteView
from rb2.ext.channel import new_id

#: The extension id — durable, spelled once: the entry point, ``Extension.id``, the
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

# -> {seen_at} — the event-level retry guard the listeners are handed events through:
# a listener hears every event once, so its key is Slack's event id; swept with `messages_seen`.
EVENTS_SEEN = SLACK.table("events_seen", key=("team_id", "event_id"), replicate=False)
# -> {kind, team_id, channel_id, channel_type, thread_ts, slack_user, tenant_id, user_id,
#     conversation_id, user_text, data, expires_at}
# What a button the channel posted stands for, behind the opaque token in its value: a
# turn waiting for its tool to be confirmed, memories waiting to be accepted. Claimed once — read and
# deleted in one transaction, so two clicks (or two instances over a shared store) cannot both act —
# and swept once expired. Does not replicate: a button outliving its instance's file just expires.
PENDING = SLACK.table("pending", key=("token",), replicate=False)
# -> {access_token, refresh_token, expires_at, seed} — the rotating bot token of one workspace
# (`tokens.RotatingBotToken`): written compare-and-swap on the refresh token, encrypted
# when the provider has a key. Per instance: a fresh instance seeds it from its configuration.
BOT_TOKENS = SLACK.table("bot_tokens", key=("team_id",), replicate=False)

# -> {account_id, tenant_id, channel_type, name, enabled_by, enabled_at, updated_by, updated_at}
# One shared location an administrator enabled. `account_id` is the service account the identity
# seam resolves the location's identity to — checked against what it answers on every message, so a row
# and an account that disagree admit nobody. Replicates under its tenant, like the account it names.
LOCATIONS = SLACK.table("locations", key=("team_id", "channel_id"))
# -> {channel_type, first_seen, last_seen, asks} — where someone asked and no location was enabled.
LOCATION_REQUESTS = SLACK.table("location_requests", key=("team_id", "channel_id"), replicate=False)
# -> {key, tenant_id, channel_type, name, requested_by, claimed_at}
# An automatic location creation in progress: written before the location's assignment is created,
# so a retry — the same message redelivered, a second message at once, another instance over the
# shared store — presents the same creation key and adopts the account the first attempt made, and
# nothing else. Deleted when the location row is written or the attempt is given up. Never replicates.
LOCATION_CLAIMS = SLACK.table("location_claims", key=("team_id", "channel_id"), replicate=False)
# -> {askers: {slack_user: {asked_at, dm, …}}, channel_type, notified_at, enabled_at}
# Who pressed *Ask an operator* in a location nobody enabled, and whether they have had their DM that it
# is on — once per person, the operators told at most every few hours. Not replicated: a
# request is this workspace's channel bookkeeping, like the location requests beside it.
OPERATOR_ASKS = SLACK.table("operator_asks", key=("team_id", "channel_id"), replicate=False)
# -> {tenant_id, account_id, private_conversation_id, shared_at}
# One text a person shared into a location's thread from their private conversation: the
# Slack message it became, whose it was and which of their conversations it came from — the record
# that a location's thread carries a person's words without the location ever having run them.
PRIVATE_SHARES = SLACK.table("private_shares", key=("team_id", "channel_id", "thread_ts", "ts"))
# -> {set_at}
# A person's standing *Always allow with review*: a location's turn that needs their own access
# starts their private turn without asking first — its answer is still held for their review. Keyed by
# the person's ragbits identity, replicated under their tenant; *Ask me every time* deletes it.
PERSONAL_ACCESS = SLACK.table("personal_access", key=("tenant_id", "user_id"))

# -> {requester_team, requester_user, started_at}
# One turn running in a thread on some process, registered by that process under a fresh run token for
# as long as it runs — only where several processes share the record store (PostgreSQL). A
# Stop that finds nothing running where it landed is addressed to these runs and nothing else, so a
# Stop never reaches a turn that began after it. Deleted by its own token when the turn ends; a row a
# crashed process left is swept with the retry guard. Never replicates.
ACTIVE_RUNS = SLACK.table("active_runs", key=("team_id", "channel_id", "thread_ts", "run"), replicate=False)
# -> {by_team, by_user, streaming_ts, requested_at}
# A Stop addressed to one registered run, for the process running it to claim, hold to its stop policy
# and act on. Keyed by the run's token and then by the request's own id — a queue per run, so
# one Stop never overwrites another waiting to be claimed (a refused one cannot hide an allowed one),
# and a late cleanup or a stale Stop only ever touches the run it named. Swept with the retry guard;
# never replicates.
STOP_REQUESTS = SLACK.table(
    "stop_requests", key=("team_id", "channel_id", "thread_ts", "run", "request"), replicate=False
)

SCHEMA = Schema(
    version=1,
    tables=[
        THREADS,
        THREADS_BY_CONVERSATION,
        MESSAGES_SEEN,
        EVENTS_SEEN,
        PENDING,
        BOT_TOKENS,
        LOCATIONS,
        LOCATION_REQUESTS,
        LOCATION_CLAIMS,
        OPERATOR_ASKS,
        PRIVATE_SHARES,
        ACTIVE_RUNS,
        STOP_REQUESTS,
    ],
)

#: How long a seen-message row is kept. Slack retries within minutes; a day is generous.
SEEN_TTL = timedelta(days=1)
#: How long a location nobody enabled stays on the console's list after the last time someone asked there.
REQUEST_TTL = timedelta(days=30)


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
    #: When the first answer of this conversation reached the thread — what decides whether a
    #: location's reply still owes its context line (a first message refused as busy left none).
    answered_at: datetime | None = None
    #: For a person's private DM thread started from a location's thread: where its answers
    #: may be shared back — the location's channel, thread and account. Every turn of the thread offers it.
    private_origin: dict | None = None
    #: In a shared location, the Slack user whose message the bot last took up in this thread: the one
    #: person whose replies continue it without naming the bot.
    last_asker: str | None = None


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


@dataclass(frozen=True)
class Location:
    """One shared location an administrator enabled: where it is on Slack, the service account it
    executes as, that account's tenant, and whether this one location is switched off. The
    account may serve other locations, so ``disabled`` lives here and not on the account."""

    team_id: str
    channel_id: str
    account_id: str
    tenant_id: str
    channel_type: str | None
    name: str | None
    enabled_by: str | None
    enabled_at: datetime | None
    updated_by: str | None = None
    updated_at: datetime | None = None
    #: How it was enabled: ``"operator"`` (the console) or ``"auto"`` (the channel's automatic policy)
    #: — and, for the second, the Slack person whose message created it.
    enabled_via: str = "operator"
    requested_by: str | None = None
    disabled: bool = False


@dataclass(frozen=True)
class LocationClaim:
    """An automatic location creation in progress: the key its account is created under."""

    team_id: str
    channel_id: str
    key: str
    tenant_id: str
    channel_type: str | None
    name: str | None
    requested_by: str


@dataclass(frozen=True)
class LocationRequest:
    """Somewhere the bot was asked and no location was enabled — the console's suggestion."""

    team_id: str
    channel_id: str
    channel_type: str | None
    first_seen: datetime
    last_seen: datetime
    asks: int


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
        answered_at=row.get("answered_at"),
        private_origin=row.get("private_origin"),
        last_asker=row.get("last_asker"),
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

    async def start_over(
        self,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        *,
        previous: Thread,
        tenant_id: str,
        owner_user_id: str,
    ) -> Thread:
        """Point a Slack thread at a fresh conversation owned by ``owner_user_id`` — the transition of
        a thread a person started in a location before the location ran as this account. The old
        conversation is left exactly as it was, with its owner, its memory and its index row gone from
        this thread only; compare-and-swap on ``previous`` so two messages arriving at once start over
        once, and the second reads the thread the first made."""
        key = (team_id, channel_id, thread_ts)
        fresh = new_id()

        def body(txn: WriteView) -> Thread:
            current = txn.get(THREADS, key)
            if current is not None and current["conversation_id"] != previous.conversation_id:
                return _thread(key, current)
            txn.delete(THREADS_BY_CONVERSATION, (previous.tenant_id, previous.conversation_id))
            row = {
                "conversation_id": fresh,
                "tenant_id": tenant_id,
                "owner_user_id": owner_user_id,
                "created_at": now_utc(),
            }
            txn.put(THREADS, key, row)
            txn.put(
                THREADS_BY_CONVERSATION,
                (tenant_id, fresh),
                {"team_id": team_id, "channel_id": channel_id, "thread_ts": thread_ts},
            )
            return _thread(key, row)

        return await self.db.awrite(body, SLACK.module_id, replicate=Context(tenant_id, fresh))

    async def set_private_origin(self, thread: Thread, origin: dict) -> None:
        """Remember, on a person's private DM thread, the location's thread it came from."""
        key = (thread.team_id, thread.channel_id, thread.thread_ts)

        def body(txn: WriteView) -> None:
            row = txn.get(THREADS, key)
            if row is not None and row["conversation_id"] == thread.conversation_id:
                row["private_origin"] = dict(origin)
                txn.put(THREADS, key, row)

        await self.db.awrite(body, SLACK.module_id, replicate=Context(thread.tenant_id, thread.conversation_id))

    async def mark_answered(self, thread: Thread) -> None:
        """Record that ``thread``'s conversation reached Slack with an answer — once, and only while
        the thread still names that conversation (a start-over since owes its own first answer)."""
        key = (thread.team_id, thread.channel_id, thread.thread_ts)

        def body(txn: WriteView) -> None:
            row = txn.get(THREADS, key)
            if row is None or row["conversation_id"] != thread.conversation_id or row.get("answered_at"):
                return
            row["answered_at"] = now_utc()
            txn.put(THREADS, key, row)

        await self.db.awrite(body, SLACK.module_id, replicate=Context(thread.tenant_id, thread.conversation_id))

    async def note_asker(self, thread: Thread, slack_user: str) -> None:
        """Record ``slack_user`` as the person the bot is answering in ``thread``, while the thread
        still names that conversation."""
        if thread.last_asker == slack_user:
            return
        key = (thread.team_id, thread.channel_id, thread.thread_ts)

        def body(txn: WriteView) -> None:
            row = txn.get(THREADS, key)
            if row is None or row["conversation_id"] != thread.conversation_id:
                return
            row["last_asker"] = slack_user
            txn.put(THREADS, key, row)

        await self.db.awrite(body, SLACK.module_id, replicate=Context(thread.tenant_id, thread.conversation_id))

    # --- locations -----------------------------------------------------------------------

    async def get_location(self, team_id: str, channel_id: str) -> Location | None:
        key = (team_id, channel_id)
        row = await self.db.aread(lambda view: view.get(LOCATIONS, key))
        return _location(key, row) if row is not None else None

    async def list_locations(self, team_id: str) -> list[Location]:
        rows = await self.db.aread(lambda view: list(view.prefix(LOCATIONS, team_id)))
        return [_location(key, row) for key, row in rows]

    async def put_location(  # noqa: PLR0913 — one place, field by field
        self,
        team_id: str,
        channel_id: str,
        *,
        account_id: str,
        tenant_id: str,
        channel_type: str | None,
        name: str | None,
        by: str,
    ) -> Location:
        """Record that ``channel_id`` was enabled as a location executing as ``account_id``, and drop it
        from the requests. Keeps who first enabled it across a re-enable."""
        key = (team_id, channel_id)

        def body(txn: WriteView) -> Location:
            existing = txn.get(LOCATIONS, key) or {}
            now = now_utc()
            row = {
                "account_id": account_id,
                "tenant_id": tenant_id,
                "channel_type": channel_type or existing.get("channel_type"),
                "name": name or existing.get("name"),
                "enabled_by": existing.get("enabled_by") or by,
                "enabled_at": existing.get("enabled_at") or now,
                "updated_by": by,
                "updated_at": now,
                "enabled_via": existing.get("enabled_via") or "operator",
                "requested_by": existing.get("requested_by"),
                "disabled": False,
            }
            txn.put(LOCATIONS, key, row)
            txn.delete(LOCATION_REQUESTS, key)
            txn.delete(LOCATION_CLAIMS, key)
            return _location(key, row)

        return await self.db.awrite(body, SLACK.module_id, replicate=Context(tenant_id))

    async def claim_location(
        self,
        team_id: str,
        channel_id: str,
        *,
        tenant_id: str,
        channel_type: str | None,
        name: str | None,
        requested_by: str,
    ) -> LocationClaim | None:
        """Begin an automatic location creation, or rejoin the one in progress: ``None`` when
        the location already has a row — enabled, disabled or left behind by an account removed since —
        which the automatic policy never touches. One transaction, so two messages at once share one
        claim and one key."""
        key = (team_id, channel_id)

        def body(txn: WriteView) -> LocationClaim | None:
            if txn.get(LOCATIONS, key) is not None:
                return None
            row = txn.get(LOCATION_CLAIMS, key)
            if row is None:
                row = {
                    "key": secrets.token_urlsafe(18),
                    "tenant_id": tenant_id,
                    "channel_type": channel_type,
                    "name": name,
                    "requested_by": requested_by,
                    "claimed_at": now_utc(),
                }
                txn.put(LOCATION_CLAIMS, key, row)
            return _claim(key, row)

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def complete_location(self, claim: LocationClaim, *, account_id: str, by: str) -> Location | None:
        """Write the automatically created location's row — only while ``claim`` is still the one in
        progress and no row exists. A row written meanwhile (an operator enabled it, or another
        attempt finished first) is answered as it is, never overwritten; a claim given up since is
        ``None``."""
        key = (claim.team_id, claim.channel_id)

        def body(txn: WriteView) -> Location | None:
            existing = txn.get(LOCATIONS, key)
            if existing is not None:
                return _location(key, existing)
            current = txn.get(LOCATION_CLAIMS, key)
            if current is None or current.get("key") != claim.key:
                return None
            now = now_utc()
            row = {
                "account_id": account_id,
                "tenant_id": claim.tenant_id,
                "channel_type": claim.channel_type,
                "name": claim.name,
                "enabled_by": by,
                "enabled_at": now,
                "updated_by": by,
                "updated_at": now,
                "enabled_via": "auto",
                "requested_by": claim.requested_by,
            }
            txn.put(LOCATIONS, key, row)
            txn.delete(LOCATION_CLAIMS, key)
            txn.delete(LOCATION_REQUESTS, key)
            return _location(key, row)

        return await self.db.awrite(body, SLACK.module_id, replicate=Context(claim.tenant_id))

    async def drop_claim(self, claim: LocationClaim) -> None:
        """Give up an automatic creation — only the one ``claim`` names."""
        key = (claim.team_id, claim.channel_id)

        def body(txn: WriteView) -> None:
            current = txn.get(LOCATION_CLAIMS, key)
            if current is not None and current.get("key") == claim.key:
                txn.delete(LOCATION_CLAIMS, key)

        await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def touch_location(self, location: Location, *, by: str, **changes: Any) -> None:
        """Stamp who changed a location last, with any of its row's ``changes`` — the account it is
        assigned to, its disabled bit."""
        key = (location.team_id, location.channel_id)

        def body(txn: WriteView) -> None:
            row = txn.get(LOCATIONS, key)
            if row is not None:
                row.update(changes, updated_by=by, updated_at=now_utc())
                txn.put(LOCATIONS, key, row)

        await self.db.awrite(body, SLACK.module_id, replicate=Context(location.tenant_id))

    async def note_request(self, team_id: str, channel_id: str, channel_type: str | None) -> None:
        """Somebody asked in a location nobody enabled: count it for the console."""
        key = (team_id, channel_id)

        def body(txn: WriteView) -> None:
            if txn.get(LOCATIONS, key) is not None:
                return
            row = txn.get(LOCATION_REQUESTS, key)
            now = now_utc()
            if row is None:
                row = {"channel_type": channel_type, "first_seen": now, "asks": 0}
            row.update(last_seen=now, asks=int(row.get("asks", 0)) + 1)
            txn.put(LOCATION_REQUESTS, key, row)

        await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def list_requests(self, team_id: str) -> list[LocationRequest]:
        rows = await self.db.aread(lambda view: list(view.prefix(LOCATION_REQUESTS, team_id)))
        return [
            LocationRequest(
                team_id=key[0],
                channel_id=key[1],
                channel_type=row.get("channel_type"),
                first_seen=row["first_seen"],
                last_seen=row["last_seen"],
                asks=int(row.get("asks", 0)),
            )
            for key, row in rows
        ]

    # --- stops relayed between processes ----------------------------------------------

    async def register_run(self, team_id: str, channel_id: str, thread_ts: str, *, requester: tuple[str, str]) -> str:
        """Register a turn running in a thread; the run's token, which only its own cleanup and the
        Stops addressed to it name."""
        run = secrets.token_urlsafe(12)
        row = {"requester_team": requester[0], "requester_user": requester[1], "started_at": now_utc()}
        await self.db.awrite(
            lambda txn: txn.put(ACTIVE_RUNS, (team_id, channel_id, thread_ts, run), row),
            SLACK.module_id,
            replicate=False,
        )
        return run

    async def unregister_run(self, team_id: str, channel_id: str, thread_ts: str, run: str) -> None:
        """The run ended: its registration and any Stop still addressed to it go — by its own token, so
        nothing of a successor's is touched."""

        def body(txn: WriteView) -> None:
            txn.delete(ACTIVE_RUNS, (team_id, channel_id, thread_ts, run))
            txn.delete_prefix(STOP_REQUESTS, team_id, channel_id, thread_ts, run)

        await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def address_stop(
        self, team_id: str, channel_id: str, thread_ts: str, *, by: tuple[str, str], streaming_ts: tuple
    ) -> int:
        """Address a Stop to every run registered in the thread now, in one transaction; how many. A
        run registered after this commits is never addressed by it."""

        def body(txn: WriteView) -> int:
            runs = [key[3] for key, _row in txn.prefix(ACTIVE_RUNS, team_id, channel_id, thread_ts)]
            now = now_utc()
            row = {"by_team": by[0], "by_user": by[1], "streaming_ts": list(streaming_ts), "requested_at": now}
            # Ordered by time, unique by a random tail: requests queue under their run, oldest first.
            request = f"{int(now.timestamp() * 1_000_000):020d}-{secrets.token_hex(4)}"
            for run in runs:
                txn.put(STOP_REQUESTS, (team_id, channel_id, thread_ts, run, request), row)
            return len(runs)

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def take_stops(self, team_id: str, channel_id: str, thread_ts: str, run: str) -> list[dict]:
        """Every Stop addressed to ``run`` and not yet claimed, oldest first, claimed — deleted by the
        read that acts on them."""

        def body(txn: WriteView) -> list[dict]:
            rows = list(txn.prefix(STOP_REQUESTS, team_id, channel_id, thread_ts, run))
            for key, _row in rows:
                txn.delete(STOP_REQUESTS, key)
            return [row for _key, row in rows]

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def pending_stops(self, team_id: str, channel_id: str, thread_ts: str, run: str) -> int:
        rows = await self.db.aread(lambda view: list(view.prefix(STOP_REQUESTS, team_id, channel_id, thread_ts, run)))
        return len(rows)

    async def runs_of(self, team_id: str, channel_id: str, thread_ts: str) -> list[str]:
        rows = await self.db.aread(lambda view: list(view.prefix(ACTIVE_RUNS, team_id, channel_id, thread_ts)))
        return [key[3] for key, _row in rows]

    async def drop_request(self, team_id: str, channel_id: str) -> bool:
        return await self.db.awrite(
            lambda txn: txn.delete(LOCATION_REQUESTS, (team_id, channel_id)), SLACK.module_id, replicate=False
        )

    async def put_pending(self, pending: Pending, *, ttl: timedelta) -> str:
        """Keep what a button stands for; returns the opaque token its value carries."""
        token = secrets.token_urlsafe(24)
        row = {**asdict(pending), "expires_at": now_utc() + ttl}
        await self.db.awrite(lambda txn: txn.put(PENDING, (token,), row), SLACK.module_id, replicate=False)
        return token

    async def peek_pending(self, token: str) -> Pending | None:
        """Where a button was offered, read without claiming it — so a click on an ephemeral message
        can be tracked in its thread before the handler claims it (expired rows read as ``None``)."""
        row = await self.db.aread(lambda view: view.get(PENDING, (token,)))
        if row is None or row["expires_at"] <= now_utc() or row.get("held"):
            return None
        return _pending_of(row)

    async def record_share(
        self,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        ts: str,
        *,
        tenant_id: str,
        account_id: str,
        conversation_id: str,
    ) -> None:
        row = {
            "tenant_id": tenant_id,
            "account_id": account_id,
            "private_conversation_id": conversation_id,
            "shared_at": now_utc(),
        }
        await self.db.awrite(
            lambda txn: txn.put(PRIVATE_SHARES, (team_id, channel_id, thread_ts, ts), row),
            SLACK.module_id,
            replicate=Context(tenant_id),
        )

    async def always_allows(self, tenant_id: str, user_id: str) -> bool:
        """Whether this person chose *Always allow with review*."""
        return await self.db.aread(lambda view: view.get(PERSONAL_ACCESS, (tenant_id, user_id))) is not None

    async def set_always_allow(self, tenant_id: str, user_id: str, *, allow: bool) -> None:
        """Record, or drop, this person's *Always allow with review*."""

        def body(txn: WriteView) -> None:
            if allow:
                txn.put(PERSONAL_ACCESS, (tenant_id, user_id), {"set_at": now_utc()})
            else:
                txn.delete(PERSONAL_ACCESS, (tenant_id, user_id))

        await self.db.awrite(body, SLACK.module_id, replicate=Context(tenant_id))

    async def shares(self, team_id: str, channel_id: str) -> list[dict]:
        rows = await self.db.aread(lambda view: list(view.prefix(PRIVATE_SHARES, team_id, channel_id)))
        return [{"thread_ts": key[2], "ts": key[3], **row} for key, row in rows]

    async def note_pending(self, token: str, **fields: Any) -> bool:
        """Add ``fields`` to what an unexpired button's row stands for — the view a form was opened as
        and where to answer its click. ``False`` when the row is gone or expired."""

        def body(txn: WriteView) -> bool:
            row = txn.get(PENDING, (token,))
            if row is None or row["expires_at"] <= now_utc() or row.get("held"):
                return False
            row["data"] = {**(row.get("data") or {}), **fields}
            txn.put(PENDING, (token,), row)
            return True

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def claim_pending(self, token: str, *, kind: str, slack_user: str) -> Pending | Literal["not_yours"] | None:
        """Claim the button ``token`` stands for, once: the :class:`Pending` the first time its own
        person clicks, ``NOT_YOURS`` (and nothing spent) for anyone else, ``None`` when it is unknown,
        expired, already claimed or of another kind."""

        def body(txn: WriteView) -> Pending | Literal["not_yours"] | None:
            row = txn.get(PENDING, (token,))
            if row is None or row.get("kind") != kind or row.get("held"):
                return None
            if row["expires_at"] <= now_utc():
                txn.delete(PENDING, (token,))
                return None
            if row["slack_user"] != slack_user:
                return NOT_YOURS
            txn.delete(PENDING, (token,))
            return _pending_of(row)

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def hold_pending(
        self, token: str, *, kind: str, slack_user: str, expect: dict[str, Any]
    ) -> Pending | Literal["not_yours"] | None:
        """Claim a form's row for the resume it stands for, in one transaction: its asker,
        unexpired, unheld, and its ``data`` still carrying every ``expect`` field — the view it was
        opened as, so a second Open replacing the view between the check and this claim refuses the
        first. Held rather than deleted: a resume that never starts is :meth:`release_pending`-d for
        the asker to submit again, and one that started is :meth:`finish_pending`-d."""

        def body(txn: WriteView) -> Pending | Literal["not_yours"] | None:
            row = txn.get(PENDING, (token,))
            if row is None or row.get("kind") != kind or row.get("held") or row["expires_at"] <= now_utc():
                return None
            if row["slack_user"] != slack_user:
                return NOT_YOURS
            data = row.get("data") or {}
            if any(data.get(name) != value for name, value in expect.items()):
                return None
            row["held"] = True
            txn.put(PENDING, (token,), row)
            return _pending_of(row)

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def release_pending(self, token: str) -> None:
        """A held row's resume did not start: it stands open again, for the asker to submit again."""

        def body(txn: WriteView) -> None:
            row = txn.get(PENDING, (token,))
            if row is not None and row.get("held"):
                row["held"] = False
                txn.put(PENDING, (token,), row)

        await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def finish_pending(self, token: str) -> None:
        """A held row's resume started: the row is spent."""
        await self.db.awrite(lambda txn: txn.delete(PENDING, (token,)), SLACK.module_id, replicate=False)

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
            stale = now_utc() - REQUEST_TTL
            doomed_requests = [key for key, row in txn.prefix(LOCATION_REQUESTS) if row["last_seen"] < stale]
            for key in doomed_requests:
                txn.delete(LOCATION_REQUESTS, key)
            swept += len(doomed_requests)
            for table, stamp in ((STOP_REQUESTS, "requested_at"), (ACTIVE_RUNS, "started_at")):
                stale = [key for key, row in txn.prefix(table) if row[stamp] < cutoff]
                for key in stale:
                    txn.delete(table, key)
                swept += len(stale)
            for table in (MESSAGES_SEEN, EVENTS_SEEN):
                doomed = [
                    key for key, row in txn.prefix(table) if row.get("seen_at") is None or row["seen_at"] < cutoff
                ]
                for key in doomed:
                    txn.delete(table, key)
                swept += len(doomed)
            return swept

        return await self.db.awrite(body, SLACK.module_id, replicate=False)


def _pending_of(row: dict) -> Pending:
    return Pending(**{name: value for name, value in row.items() if name not in ("expires_at", "held")})


def _location(key: tuple, row: dict) -> Location:
    return Location(
        team_id=key[0],
        channel_id=key[1],
        account_id=row["account_id"],
        tenant_id=row["tenant_id"],
        channel_type=row.get("channel_type"),
        name=row.get("name"),
        enabled_by=row.get("enabled_by"),
        enabled_at=row.get("enabled_at"),
        updated_by=row.get("updated_by"),
        updated_at=row.get("updated_at"),
        enabled_via=row.get("enabled_via") or "operator",
        requested_by=row.get("requested_by"),
        disabled=bool(row.get("disabled")),
    )


def _claim(key: tuple, row: dict) -> LocationClaim:
    return LocationClaim(
        team_id=key[0],
        channel_id=key[1],
        key=row["key"],
        tenant_id=row["tenant_id"],
        channel_type=row.get("channel_type"),
        name=row.get("name"),
        requested_by=row["requested_by"],
    )


# --- the erase hooks -------------------------------------------------------------------


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """The extension's ``on_erase`` hook: the thread mapping dies with its conversation. The next
    message in that Slack thread starts a fresh conversation — deliberately, because the erased one
    is gone on both sides and must not be silently continued under a new id."""
    counts = {THREADS.name: 0, THREADS_BY_CONVERSATION.name: 0}
    # A share keeps the Slack message it became, but no longer names the private conversation erased.
    for key, row in list(view.prefix(PRIVATE_SHARES)):
        if row.get("tenant_id") == tenant_id and row.get("private_conversation_id") == conversation_id:
            view.put(PRIVATE_SHARES, key, {**row, "private_conversation_id": None})
    index = view.get(THREADS_BY_CONVERSATION, (tenant_id, conversation_id))
    if index is not None:
        if view.delete(THREADS, (index["team_id"], index["channel_id"], index["thread_ts"])):
            counts[THREADS.name] += 1
        view.delete(THREADS_BY_CONVERSATION, (tenant_id, conversation_id))
        counts[THREADS_BY_CONVERSATION.name] += 1
    return counts


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every thread mapping and enabled location of one
    tenant — the threads reached through
    the tenant-led index *before* that index is swept — ``threads`` itself is keyed by Slack's names
    and a tenant-prefix delete on it would miss every row."""
    counts = {THREADS.name: 0}
    for _key, index in view.prefix(THREADS_BY_CONVERSATION, tenant_id):
        if view.delete(THREADS, (index["team_id"], index["channel_id"], index["thread_ts"])):
            counts[THREADS.name] += 1
    counts[THREADS_BY_CONVERSATION.name] = view.delete_prefix(THREADS_BY_CONVERSATION, tenant_id)
    # A location belongs to the tenant it was bound to; its row carries the tenant in its value, like a
    # thread's, so it is found by scanning — bounded by the locations one workspace enabled.
    doomed = [key for key, row in view.prefix(LOCATIONS) if row.get("tenant_id") == tenant_id]
    for key in doomed:
        view.delete(LOCATIONS, key)
    counts[LOCATIONS.name] = len(doomed)
    shares = [key for key, row in view.prefix(PRIVATE_SHARES) if row.get("tenant_id") == tenant_id]
    for key in shares:
        view.delete(PRIVATE_SHARES, key)
    counts[PRIVATE_SHARES.name] = len(shares)
    counts[PERSONAL_ACCESS.name] = view.delete_prefix(PERSONAL_ACCESS, tenant_id)
    claims = [key for key, row in view.prefix(LOCATION_CLAIMS) if row.get("tenant_id") == tenant_id]
    for key in claims:
        view.delete(LOCATION_CLAIMS, key)
    counts[LOCATION_CLAIMS.name] = len(claims)
    return counts
