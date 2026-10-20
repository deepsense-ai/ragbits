"""The bot token: a fixed string, or a credential Slack rotates (ADR 0178).

Every Slack API call the channel makes asks a :class:`TokenProvider` for the token *at that moment*
— the outbound client, a file download, a listener's client alike — so a rotation lands on the next
call and nothing holds a token frozen at boot. ``slack(bot_token=...)`` takes either a string
(:class:`StaticToken`) or a provider; :class:`RotatingBotToken` is the built-in one for an app with
Slack's token rotation switched on.

Rotation, as Slack does it: ``oauth.v2.access`` with ``grant_type=refresh_token`` trades the
current refresh token for a new access token (about twelve hours) and, usually, a new refresh token
— after which the old refresh token is dead. Two instances refreshing at once would therefore each
spend the other's refresh token, so the row is written with **compare-and-swap on the refresh
token**: a write lands only if the stored refresh token is still the one this instance refreshed
from, and an instance that lost the race adopts the row the winner wrote. Inside one process an
``asyncio.Lock`` with a double-checked re-read keeps concurrent calls from refreshing twice.

The row lives in the channel's own table ``slack/bot_tokens`` (one per workspace), encrypted with a
Fernet key when one is given — the access and refresh tokens are the workspace's bot credential.
It does not replicate: an instance that has no row seeds one from the refresh token it was
configured with, and the row is reseeded when that configured token changes (a reinstall).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, runtime_checkable

from cryptography.fernet import Fernet, InvalidToken
from rb2.db import Database, WriteView
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from .store import BOT_TOKENS, SLACK

logger = logging.getLogger("serve")

#: A token this close to its expiry is refreshed before use, so a call never carries one that dies
#: in flight.
REFRESH_BUFFER_S = 60.0
#: Slack's refresh answers that no retry will fix: the refresh token is spent or revoked.
_TERMINAL = frozenset({"invalid_refresh_token", "token_revoked", "invalid_auth", "invalid_grant"})
_DEFAULT_LIFETIME_S = 43_200
_ENC_PREFIX = "fernet:"

#: What refreshes a token: the current refresh token in, Slack's ``oauth.v2.access`` answer out
#: (``access_token``, ``expires_in``, optionally ``refresh_token``). The default calls Slack; a test
#: hands in a recorder.
Refresher = Callable[[str], Awaitable[dict[str, Any]]]


class BotTokenUnavailable(RuntimeError):
    """No bot token can be had: the refresh token was refused for good, or none is configured."""


@runtime_checkable
class TokenProvider(Protocol):
    """Where the channel gets the bot token for one Slack API call.

    A provider whose token Slack rotates says so with ``rotates = True`` (read with ``getattr``, so a
    provider without the attribute is a static one): the app manifest the Channels page generates
    then keeps token rotation on (ADR 0182).
    """

    async def token(self) -> str: ...


@dataclass(frozen=True)
class StaticToken:
    """A bot token that does not rotate — the ``xoxb-…`` string an app without rotation issues."""

    value: str

    async def token(self) -> str:
        return self.value


@dataclass(frozen=True)
class _Row:
    access_token: str | None
    refresh_token: str
    expires_at: datetime | None
    seed: str

    def fresh(self, now: datetime, buffer_s: float) -> bool:
        return (
            self.access_token is not None
            and self.expires_at is not None
            and now < self.expires_at - timedelta(seconds=buffer_s)
        )


class RotatingBotToken:
    """A bot token Slack rotates, refreshed on demand and shared through the channel's store.

    ``client_id`` and ``client_secret`` are the Slack app's OAuth client; ``refresh_token`` is the
    ``xoxe-…`` refresh token Slack issued at install, used only to seed the stored row. ``encryption_key``
    (a Fernet key) encrypts the stored tokens; without one they are stored as they are, which only a
    database that encrypts every record should accept. Every value is required and refused at
    construction when empty.

    The channel binds the provider to its database and workspace when it starts (:meth:`bind`); a
    call before that is a programming error, not a missing token.
    """

    rotates = True

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        encryption_key: str | None = None,
        refresh_buffer_s: float = REFRESH_BUFFER_S,
        refresher: Refresher | None = None,
    ) -> None:
        missing = [
            name
            for name, value in (
                ("client_id", client_id),
                ("client_secret", client_secret),
                ("refresh_token", refresh_token),
            )
            if not isinstance(value, str) or not value.strip()
        ]
        if missing:
            raise ValueError(
                "RotatingBotToken needs " + ", ".join(missing) + " — pass them to rb2.slack.RotatingBotToken(...)"
            )
        self._client_id, self._client_secret = client_id, client_secret
        self._initial = refresh_token
        self._seed = hashlib.sha256(refresh_token.encode()).hexdigest()[:16]
        self._fernet = Fernet(encryption_key) if encryption_key else None
        self._buffer_s = refresh_buffer_s
        self._refresher = refresher or self._oauth_refresh
        self._lock = asyncio.Lock()
        self._db: Database | None = None
        self._team_id: str | None = None

    def bind(self, db: Database, team_id: str) -> None:
        """Where the row lives: the channel's database, keyed by its one workspace."""
        self._db, self._team_id = db, team_id

    async def token(self) -> str:
        row = await self._read()
        if row.fresh(_now(), self._buffer_s):
            assert row.access_token is not None
            return row.access_token
        async with self._lock:
            # Re-read under the lock: another caller in this process may have refreshed already.
            row = await self._read()
            if row.fresh(_now(), self._buffer_s):
                assert row.access_token is not None
                return row.access_token
            return await self._refresh(row)

    # --- the refresh --------------------------------------------------------------------------------

    async def _refresh(self, row: _Row) -> str:
        try:
            answer = await self._refresher(row.refresh_token)
        except SlackApiError as exc:
            error = str((getattr(exc, "response", None) or {}).get("error") or exc)
            latest = await self._read()
            if latest.refresh_token != row.refresh_token:
                # Another instance rotated first and our refresh token was already spent: theirs is ours.
                logger.info("Slack bot token was rotated elsewhere (%s) — adopting it", error)
                if latest.fresh(_now(), self._buffer_s):
                    assert latest.access_token is not None
                    return latest.access_token
                return await self._refresh(latest)
            if error in _TERMINAL:
                raise BotTokenUnavailable(
                    f"Slack refused the bot's refresh token ({error}) — reinstall the app and pass the new "
                    "refresh token to RotatingBotToken"
                ) from exc
            raise
        access = str(answer["access_token"])
        refreshed = _Row(
            access_token=access,
            refresh_token=str(answer.get("refresh_token") or row.refresh_token),
            expires_at=_now() + timedelta(seconds=int(answer.get("expires_in") or _DEFAULT_LIFETIME_S)),
            seed=self._seed,
        )
        winner = await self._swap(row.refresh_token, refreshed)
        if winner.refresh_token != refreshed.refresh_token or winner.access_token != refreshed.access_token:
            logger.info("Slack bot token: another instance refreshed concurrently — adopting its token")
            if winner.access_token is not None:
                return winner.access_token
        else:
            logger.info("Slack bot token refreshed (expires %s)", refreshed.expires_at)
        return access

    async def _oauth_refresh(self, refresh_token: str) -> dict[str, Any]:
        response = await AsyncWebClient().oauth_v2_access(
            client_id=self._client_id,
            client_secret=self._client_secret,
            grant_type="refresh_token",
            refresh_token=refresh_token,
        )
        return dict(response.data) if isinstance(response.data, dict) else {}

    # --- the row ------------------------------------------------------------------------------------

    def _bound(self) -> tuple[Database, str]:
        if self._db is None or self._team_id is None:
            raise RuntimeError("RotatingBotToken is not bound — the Slack channel binds it when it starts")
        return self._db, self._team_id

    async def _read(self) -> _Row:
        """The stored row — seeded from the configured refresh token when there is none, or when the
        configuration names a different one than the row was seeded from."""
        db, team_id = self._bound()
        current = await db.aread(lambda view: view.get(BOT_TOKENS, (team_id,)))
        if current is not None and current.get("seed") == self._seed:
            return self._decode(current)

        def body(txn: WriteView) -> dict:
            stored = txn.get(BOT_TOKENS, (team_id,))
            if stored is not None and stored.get("seed") == self._seed:
                return stored  # seeded by a concurrent caller in between
            seeded = self._encode(
                _Row(access_token=None, refresh_token=self._initial, expires_at=None, seed=self._seed)
            )
            txn.put(BOT_TOKENS, (team_id,), seeded)
            return seeded

        return self._decode(await db.awrite(body, SLACK.module_id, replicate=False))

    async def _swap(self, previous_refresh_token: str, row: _Row) -> _Row:
        """Write ``row`` only if the stored refresh token is still ``previous_refresh_token``; returns
        whatever the row is afterwards — ours, or the newer one another instance wrote."""
        db, team_id = self._bound()
        encoded = self._encode(row)

        def body(txn: WriteView) -> dict:
            stored = txn.get(BOT_TOKENS, (team_id,))
            if stored is not None and self._decode(stored).refresh_token != previous_refresh_token:
                return stored
            txn.put(BOT_TOKENS, (team_id,), encoded)
            return encoded

        return self._decode(await db.awrite(body, SLACK.module_id, replicate=False))

    def _encode(self, row: _Row) -> dict:
        return {
            "access_token": self._seal(row.access_token) if row.access_token is not None else None,
            "refresh_token": self._seal(row.refresh_token),
            "expires_at": row.expires_at,
            "seed": row.seed,
        }

    def _decode(self, value: dict) -> _Row:
        access = value.get("access_token")
        return _Row(
            access_token=self._open(access) if access is not None else None,
            refresh_token=self._open(value["refresh_token"]),
            expires_at=value.get("expires_at"),
            seed=str(value.get("seed") or ""),
        )

    def _seal(self, plain: str) -> str:
        if self._fernet is None:
            return plain
        return _ENC_PREFIX + self._fernet.encrypt(plain.encode()).decode("ascii")

    def _open(self, stored: str) -> str:
        if not stored.startswith(_ENC_PREFIX):
            return stored
        if self._fernet is None:
            raise BotTokenUnavailable("the stored Slack bot token is encrypted and no encryption_key was given")
        try:
            return self._fernet.decrypt(stored[len(_ENC_PREFIX) :].encode("ascii")).decode()
        except InvalidToken as exc:
            raise BotTokenUnavailable("the stored Slack bot token does not decrypt with this encryption_key") from exc


def as_provider(bot_token: str | TokenProvider) -> TokenProvider:
    """``slack(bot_token=...)`` accepts either; the channel only ever holds a provider."""
    if isinstance(bot_token, str):
        if not bot_token.strip():
            raise ValueError(
                "the Slack channel needs bot_token — pass it to rb2.slack.slack(...); "
                "a main file that keeps it in the environment reads it there"
            )
        return StaticToken(bot_token)
    if isinstance(bot_token, TokenProvider):
        return bot_token
    raise ValueError("bot_token must be a token string or a TokenProvider (an object with `async def token()`)")


def _now() -> datetime:
    return datetime.now(timezone.utc)


__all__ = ["BotTokenUnavailable", "Refresher", "RotatingBotToken", "StaticToken", "TokenProvider", "as_provider"]
