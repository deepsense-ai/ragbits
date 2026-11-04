"""*Ask an operator*: a person in a location nobody enabled asks for it, once, and is told when it is on
(ADR 0213).

The refusal in a never-enabled location carries the button. Its value is signed — the workspace and the
location, nothing else — so a click is the clicker's own request, registered durably in
``slack/operator_asks``: once per person per location (a second click says it is already asked), and the
operators are told at most once per :data:`NOTIFY_EVERY` per location however many people ask.

Who is told is the application's choice, never a guess. The console always lists the request — the
location's *Requested* row says how many asked and when — and two explicit deliveries may be configured
on ``slack(...)``: ``operator_channel`` (a Slack channel the operators read, posted to as the bot) and
``notify_operators`` (an application callable — e-mail, a pager, a ticket). Nothing DMs workspace
members at large, and nothing reads who an "admin" is from Slack: a Slack channel manager is not a
ragbits operator.

When the location is enabled — by an operator, or by the automatic policy — everyone who asked gets one
DM saying so. Delivery is recorded per person, retried by the channel's sweep while it fails, and
never repeated once sent.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from rb2.db import WriteView

from .i18n import tr
from .store import OPERATOR_ASKS, SLACK, ThreadStore, now_utc

logger = logging.getLogger("serve")

ASK_OPERATOR = "ragbits_slack_ask_operator"
#: The operators are told about one place at most this often, however many people ask.
NOTIFY_EVERY = timedelta(hours=6)
#: A completion DM still failing after this long is given up.
DM_GIVE_UP = timedelta(days=7)
#: A DM claimed this long ago and never marked (its sender died) is due again.
SEND_STALE = timedelta(minutes=10)

ASKED = "Done — the administrators who can enable this have been asked. I'll DM you when I'm on here."
ALREADY_ASKED = "You've already asked — I'll DM you when I'm on here."
ASK_NOT_MEMBER = "I couldn't confirm you're in this channel, so I didn't ask anyone. Try again in a moment."
ASK_EXPIRED = "I couldn't tell which location that was for — mention me again and use the new button."
NOW_ON = "I'm on in {location} now — mention me there and I'll answer, using {location}'s own access."
ASK_LABEL = "Ask an operator"
ASK_HELP = "Tells the administrators who can enable this channel. You'll get a DM when it's on."


@dataclass(frozen=True)
class OperatorRequest:
    """What an operator delivery is told: where, how many have asked, who asked now (a Slack user
    id), and where the console lists it."""

    team_id: str
    channel_id: str
    channel_type: str | None
    asks: int
    asked_by: str
    console_hint: str


#: An application's own delivery, given the request — best-effort, its failure logged.
OperatorNotifier = Callable[[OperatorRequest], Awaitable[None]]


def ask_value(secret: str, team_id: str, channel_id: str) -> str:
    """The button's value: the location, signed — useless to anyone who edits it."""
    target = f"{team_id}:{channel_id}"
    return f"{target}:{_mac(secret, target)}"


def read_ask_value(secret: str, value: str) -> tuple[str, str] | None:
    target, sep, mac = value.rpartition(":")
    parts = target.split(":")
    if not sep or len(parts) != 2 or not all(parts) or not hmac.compare_digest(mac, _mac(secret, target)):
        return None
    return parts[0], parts[1]


def _mac(secret: str, message: str) -> str:
    return hmac.new(secret.encode(), b"rb2-slack/ask-operator:" + message.encode(), hashlib.sha256).hexdigest()[:32]


def ask_blocks(text: str, value: str) -> list[dict]:
    """The never-enabled refusal with its button."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": tr(ASK_LABEL)},
                    "action_id": ASK_OPERATOR,
                    "value": value,
                }
            ],
        },
        {"type": "context", "elements": [{"type": "mrkdwn", "text": tr(ASK_HELP)}]},
    ]


@dataclass(frozen=True)
class Registered:
    """What one click did: ``new`` — this person had not asked before; ``notify`` — the operators are
    due to be told now; ``asks`` — how many people have asked about this location."""

    new: bool
    notify: bool
    asks: int


class OperatorAsks:
    """The durable record behind the button — one row per location, in the channel's own namespace."""

    def __init__(self, store: ThreadStore) -> None:
        self.db = store.db

    async def register(self, team_id: str, channel_id: str, channel_type: str | None, slack_user: str) -> Registered:
        """Record ``slack_user``'s ask, once, and whether the operators are due to be told — decided
        and stamped in one transaction, so concurrent clicks notify once."""
        key = (team_id, channel_id)
        now = now_utc()

        def body(txn: WriteView) -> Registered:
            row = txn.get(OPERATOR_ASKS, key) or {"askers": {}, "channel_type": channel_type, "notified_at": None}
            askers = dict(row.get("askers") or {})
            new = slack_user not in askers
            if new:
                askers[slack_user] = {"asked_at": now, "dm": "waiting"}
            last = row.get("notified_at")
            notify = new and (last is None or last <= now - NOTIFY_EVERY)
            row.update(askers=askers, channel_type=row.get("channel_type") or channel_type)
            if notify:
                row["notified_at"] = now
            txn.put(OPERATOR_ASKS, key, row)
            return Registered(new=new, notify=notify, asks=len(askers))

        return await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def summary(self, team_id: str) -> dict[str, dict[str, Any]]:
        """Per location: how many asked and when last — what the console's Requested rows say."""
        rows = await self.db.aread(lambda view: list(view.prefix(OPERATOR_ASKS, team_id)))
        out = {}
        for key, row in rows:
            askers = row.get("askers") or {}
            stamps = [entry.get("asked_at") for entry in askers.values() if isinstance(entry, dict)]
            out[key[1]] = {
                "asks": len(askers),
                "last": max(stamps) if stamps else None,
                "channel_type": row.get("channel_type"),
                # Still waiting for an operator: not enabled since, and not dismissed.
                "open": row.get("enabled_at") is None and not row.get("dismissed"),
            }
        return out

    async def dismiss(self, team_id: str, channel_id: str) -> None:
        """An operator dismissed the request: it leaves the console's list; nobody is DMed."""
        key = (team_id, channel_id)

        def body(txn: WriteView) -> None:
            row = txn.get(OPERATOR_ASKS, key)
            if row is not None:
                row["dismissed"] = True
                txn.put(OPERATOR_ASKS, key, row)

        await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def enabled(self, team_id: str, channel_id: str) -> None:
        """The location is on: every asker still waiting is due their DM."""
        key = (team_id, channel_id)
        now = now_utc()

        def body(txn: WriteView) -> None:
            row = txn.get(OPERATOR_ASKS, key)
            if row is None:
                return
            askers = dict(row.get("askers") or {})
            for user, entry in askers.items():
                if entry.get("dm") == "waiting":
                    askers[user] = {**entry, "dm": "due", "due_at": now}
            row.update(askers=askers, enabled_at=row.get("enabled_at") or now)
            txn.put(OPERATOR_ASKS, key, row)

        await self.db.awrite(body, SLACK.module_id, replicate=False)

    async def due(self, team_id: str) -> list[tuple[str, str]]:
        """``(channel, user)`` of every completion DM due and not yet sent."""
        rows = await self.db.aread(lambda view: list(view.prefix(OPERATOR_ASKS, team_id)))
        now = now_utc()
        return [
            (key[1], user)
            for key, row in rows
            for user, entry in (row.get("askers") or {}).items()
            if isinstance(entry, dict) and _claimable(entry, now)
        ]

    async def claim(self, team_id: str, channel_id: str, slack_user: str) -> str | None:
        """Claim one due DM for one attempt; the attempt's id, which only its own outcome may name —
        ``None`` when it is not due (another deliverer holds it, or it was sent)."""
        attempt = secrets.token_hex(8)
        return attempt if await self._mark(team_id, channel_id, slack_user, "claim", attempt) else None

    async def mark(self, team_id: str, channel_id: str, slack_user: str, outcome: str, attempt: str) -> bool:
        """Record one attempt's outcome — ``sent``, ``failed`` (due again) or ``skipped`` (the person
        left the location: never sent) — only while ``attempt`` still holds the claim: a sender whose claim
        went stale and was taken over cannot overwrite the one that took it."""
        return await self._mark(team_id, channel_id, slack_user, outcome, attempt)

    async def _mark(self, team_id: str, channel_id: str, slack_user: str, outcome: str, attempt: str) -> bool:
        key = (team_id, channel_id)
        now = now_utc()

        def body(txn: WriteView) -> bool:
            row = txn.get(OPERATOR_ASKS, key)
            entry = ((row or {}).get("askers") or {}).get(slack_user)
            if row is None or not isinstance(entry, dict) or entry.get("dm") not in ("due", "sending"):
                return False
            if outcome == "claim":
                if not _claimable(entry, now):
                    return False
                entry = {**entry, "dm": "sending", "claimed_at": now, "attempt": attempt}
            elif entry.get("dm") != "sending" or entry.get("attempt") != attempt:
                return False
            elif outcome == "sent":
                entry = {**entry, "dm": "sent", "sent_at": now}
            elif outcome == "skipped":
                entry = {**entry, "dm": "skipped", "skipped_at": now}
            else:
                attempts = int(entry.get("attempts", 0)) + 1
                due_at = entry.get("due_at") or now
                given_up = isinstance(due_at, datetime) and due_at <= now - DM_GIVE_UP
                entry = {**entry, "dm": "given_up" if given_up else "due", "attempts": attempts}
            row["askers"] = {**row["askers"], slack_user: entry}
            txn.put(OPERATOR_ASKS, key, row)
            return True

        return await self.db.awrite(body, SLACK.module_id, replicate=False)


def _claimable(entry: dict, now: datetime) -> bool:
    """Due, or claimed by a sender that never said how it went."""
    if entry.get("dm") == "due":
        return True
    claimed = entry.get("claimed_at")
    return entry.get("dm") == "sending" and isinstance(claimed, datetime) and claimed <= now - SEND_STALE


async def deliver_completion_dms(runtime: Any, store: ThreadStore, client: Any, team_id: str) -> int:
    """Send every due completion DM; how many were sent. Each is claimed for one attempt, and sent only
    while the location is enabled *now* (a location disabled or removed since says nothing — the DM stays due
    for when it is on again) and the person is still in it, by Slack's own answer (one who left is
    never told the name of a private channel). Delivery is **at least once**: a sender that dies
    between Slack's answer and recording it leaves the claim to go stale and be taken over, which can
    send that one DM again; a failure is retried by the next sweep, given up after a week."""
    from .home import memberships  # the Home tab's membership read: one rule for who is in a location
    from .locations import location_principal

    asks = OperatorAsks(store)
    sent = 0
    for channel_id, user in await asks.due(team_id):
        if not hasattr(await location_principal(runtime, store, team_id, channel_id), "user_id"):
            continue  # not on now: left due
        attempt = await asks.claim(team_id, channel_id, user)
        if attempt is None:
            continue
        member_of = await memberships(client, user)
        if member_of is None:
            await asks.mark(team_id, channel_id, user, "failed", attempt)
            continue
        if channel_id not in member_of:
            await asks.mark(team_id, channel_id, user, "skipped", attempt)
            continue
        try:
            opened = await client.web.conversations_open(users=user)
            dm = ((opened.get("channel") if hasattr(opened, "get") else None) or {}).get("id")
            if not dm:
                raise RuntimeError("conversations.open named no channel")
            await client.post_message(channel=dm, thread_ts=None, text=tr(NOW_ON).format(location=f"<#{channel_id}>"))
        except Exception as exc:
            logger.info("Slack: the completion DM for %s about %s failed: %s", user, channel_id, exc)
            await asks.mark(team_id, channel_id, user, "failed", attempt)
            continue
        await asks.mark(team_id, channel_id, user, "sent", attempt)
        sent += 1
    return sent


__all__ = [
    "ASK_OPERATOR",
    "location_enabled",
    "OperatorAsks",
    "OperatorNotifier",
    "OperatorRequest",
    "ask_blocks",
    "ask_value",
    "deliver_completion_dms",
    "read_ask_value",
]


async def location_enabled(runtime: Any, store: ThreadStore, client: Any, team_id: str, channel_id: str) -> None:
    """A location was enabled: everyone who asked is due their DM, and it is attempted now where a Slack
    client is at hand — the channel's sweep retries what fails. Best-effort: enabling never fails on it."""
    try:
        await OperatorAsks(store).enabled(team_id, channel_id)
        if client is not None:
            await deliver_completion_dms(runtime, store, client, team_id)
    except Exception:
        logger.warning("Slack: telling the people who asked that %s is on failed", channel_id, exc_info=True)
