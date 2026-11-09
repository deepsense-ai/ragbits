"""The Slack connection: who a signed-in person is on Slack, and a user token to read Slack as them.

Offered in the connections panel beside every other tool, because that is where a person expects
to connect something. One consent records two things (ADR 0177):

- the **account link** — which Slack user the person is, recorded through the identity seam
  (``runtime.link_identity``, ADR 0186) under the subject ``<team>:<user>``, which is what the Slack
  channel resolves every inbound message by. The identity contributor owns the rule — a live,
  same-tenant account whose own verified address Slack asserts — and its refusal is shown in the
  popup verbatim;
- a **user token** — Slack OAuth v2's ``authed_user`` token, for the user scopes the main file
  declared (read-only by default), which the agent's Slack tools (``user_tools.py``) act with. It is
  the person's own access: the tools see exactly the conversations the person can.

The consent is Slack's OAuth v2 screen (``oauth/v2/authorize`` with ``user_scope=`` and the
workspace pinned), run through the connections extension's ordinary authorize/callback round trip.
Who consented is read from ``oauth.v2.access`` (``authed_user.id``, ``team.id``) and the address
from ``users.info`` with the token just issued — Slack's OpenID sign-in cannot be combined with any
other scope, so it is no longer what runs.

With token rotation on in the Slack app, the token expires (12 hours) and comes with a refresh
token; :meth:`SlackAccountLink.resolve` refreshes it lazily, a minute before expiry, under a lock
per person and after re-reading the grant, and persists the rotated pair. A refresh Slack refuses
for good (``invalid_refresh_token``, ``token_revoked``, ``invalid_auth``) forgets the grant: the
panel reads Disconnected and Connect is the way back. The identity link survives that — the person
is still who they were on Slack — and only *Disconnect* forgets both.

Who the link is *for* comes from the scope key the connections router minted from the signed-in
principal at authorize time and bound to the single-use state row; this resolver defines that key's
shape (length-prefixed, like ``OAuth2Resolver``'s) and decodes its own encoding at callback.

The main file declares the connection with the OAuth client Slack issued (``declare_connection(conns,
client_id=..., client_secret=...)``) and adds the channel with ``app.add_channel(slack(...))``; the
two meet when the channel mounts, which hands every link on the catalog the runtime and the one
workspace the channel trusts (ADR 0175). An app that lets people connect Slack from the web without
the channel uses :func:`account_link` instead: it hands the links the runtime and a
:class:`SlackWorkspace` — the workspace and nothing a conversation channel needs. Nothing here reads
the environment.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import urlencode

import httpx
from rb2.connections.base import ConnectionGrant, ConnectionSpec, GrantRefused
from rb2.connections.store import ConnectionGrantStore, GrantRevoked
from rb2.ext import Extension, Server, ServerContext
from rb2.ext.channel import AgentRuntime
from rb2.ext.identity import Absent, LinkRefused

from .config import connections_callback_url, validate_public_url
from .store import EXTENSION_ID
from .user_tools import SlackUserTools
from .web_api import SlackCallError, SlackWebApi

if TYPE_CHECKING:
    from rb2.connections import Connections

logger = logging.getLogger("serve")

#: The identity provider name a Slack subject is linked under, and the connection's id in the
#: panel — both the extension's own id (ADR 0020).
PROVIDER = EXTENSION_ID
CONNECTION_ID = EXTENSION_ID

SLACK_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"

#: What the link itself needs, whatever else is declared: ``users.info`` on the person who
#: consented, with their address — the identity seam matches the account by it.
LINK_USER_SCOPES = ("users:read", "users:read.email")

#: The user scopes the agent's Slack tools are granted by default: read-only. Search, the history of
#: every conversation type the person is in, the conversation and member lists, and shared files.
DEFAULT_USER_SCOPES = (
    "search:read",
    "channels:read",
    "channels:history",
    "groups:read",
    "groups:history",
    "im:read",
    "im:history",
    "mpim:read",
    "mpim:history",
    "users:read",
    "users:read.email",
    "files:read",
)

#: What :meth:`SlackAccountLink.adopt` made of a token issued outside the connection.
AdoptOutcome = Literal["adopted", "refused", "retry"]

#: A refresh Slack answers with one of these will never succeed: the grant is forgotten.
TERMINAL_REFRESH_ERRORS = frozenset({"invalid_refresh_token", "token_revoked", "invalid_auth", "invalid_grant"})

#: Refresh this long before Slack's expiry, so a token is never handed to a tool with seconds left.
REFRESH_BUFFER_S = 60


class LinkWorkspace(Protocol):
    """What an account link reads from whoever attaches it: the one workspace it pins consent to and
    the callback Slack returns the browser to. The channel's :class:`~rb2.slack.config.SlackSettings`
    is one; :class:`SlackWorkspace` is the one an app without the channel passes."""

    @property
    def team_id(self) -> str: ...

    def callback_url(self) -> str: ...


@dataclass(frozen=True)
class SlackWorkspace:
    """The workspace an account link serves when no Slack channel is added — only what linking reads.

    ``team_id`` is the workspace people connect from (any other is refused at callback);
    ``public_url``, when given, is where Slack returns the browser instead of ``BASE_URL`` (a tunnel
    in development, as ``SlackSettings.callback_on_public_url``). No signing secret or bot token: an
    app without the channel verifies no inbound Slack request and answers none.
    """

    team_id: str
    public_url: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.team_id, str) or not self.team_id.strip() or self.team_id != self.team_id.strip():
            raise ValueError("SlackWorkspace needs team_id — the workspace people connect their Slack account from")
        object.__setattr__(self, "public_url", validate_public_url(self.public_url))

    def callback_url(self) -> str:
        """The account-link callback Slack's consent screen returns the browser to."""
        return connections_callback_url(self.public_url)


def slack_subject(team_id: str, user_id: str) -> str:
    """The linked-identity subject for a Slack user. Slack's user id is scoped to one workspace, so
    the workspace is part of the subject — the same pair every inbound event carries."""
    return f"{team_id}:{user_id}"


class SlackAccountLink:
    """The connection's resolver: ``CredentialResolver`` + ``Connectable`` + ``Validatable`` +
    ``Disconnectable``, all structurally (see ``rb2.connections.base``).

    ``client_id`` / ``client_secret`` are the OAuth client Slack issued the app; ``user_scopes`` the
    user token's scopes (``LINK_USER_SCOPES`` are always added). The credential :meth:`resolve`
    hands out is the person's user token. The runtime (for :meth:`handle_callback` and
    :meth:`on_disconnect`) and the workspace (to pin the consent screen and refuse any other) are
    the channel's, handed over by its ``mount`` (:func:`attach_runtime`), or the app's own
    :class:`SlackWorkspace` through :func:`account_link`; a link nobody attached refuses with a reason
    rather than recording a link nothing will read.
    """

    #: One person's Slack token under one person's key (ADR 0202) — never bindable to a location all the
    #: same: the Slack administration refuses it, because it is that person's view of Slack.
    credential_scope = "account"

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        user_scopes: Iterable[str] = DEFAULT_USER_SCOPES,
        http: httpx.AsyncClient | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        missing = [name for name, value in (("client_id", client_id), ("client_secret", client_secret)) if not value]
        if missing:
            raise ValueError(
                "the Slack connection needs " + " and ".join(missing) + " — the OAuth client Slack issued "
                "the app (Basic Information → App Credentials)"
            )
        if isinstance(user_scopes, str):
            raise TypeError("user_scopes takes a list of Slack scopes, e.g. ['search:read', 'channels:history']")
        requested = [scope.strip() for scope in user_scopes]
        if any(not scope or "," in scope or " " in scope for scope in requested):
            raise ValueError(f"user_scopes must be single Slack scope names, got {requested!r}")
        self._client_id = client_id
        self._client_secret = client_secret
        # Ordered and de-duplicated: the consent screen lists them in this order.
        self._scopes = tuple(dict.fromkeys([*LINK_USER_SCOPES, *requested]))
        self._runtime: AgentRuntime | None = None
        self._settings_: LinkWorkspace | None = None
        self._http = http
        self._timeout_s = timeout_s
        # One lock per person, so two turns arriving on an expired token rotate it once: Slack
        # invalidates a refresh token the moment it is used, and the loser would refresh into a
        # refusal and forget a grant the winner just renewed.
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def user_scopes(self) -> tuple[str, ...]:
        """Every user scope the consent asks for — what the Slack app's manifest must list."""
        return self._scopes

    def attach(self, runtime: AgentRuntime, settings: LinkWorkspace) -> None:
        """Hand the link the runtime it records links through and the workspace it pins consent to."""
        self._runtime = runtime
        self._settings_ = settings

    @property
    def team_id(self) -> str | None:
        """The workspace this link was attached with, ``None`` before it was."""
        return self._settings_.team_id if self._settings_ is not None else None

    # --- CredentialResolver -----------------------------------------------------------------------

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        """Tenant-qualified and length-prefixed, for the reason ``OAuth2Resolver`` gives: a bare
        ``user_id`` is not unique across tenants, and a plain separator is forgeable when a host
        supplies both halves. Empty when either half is missing — not an identity."""
        if not user_id or not tenant_id:
            return ""
        return f"{len(tenant_id)}:{tenant_id}:{user_id}"

    @staticmethod
    def decode_scope_key(scope_key: str) -> tuple[str, str]:
        """``(tenant_id, user_id)`` from a key this resolver minted. Refuses anything else — a
        malformed prefix, a missing separator, an empty half — because a link recorded or forgotten
        for ``user_id=""`` is the failure this decoding exists to make impossible."""
        length, _, rest = scope_key.partition(":")
        if not length.isdigit():
            raise ValueError("not a scope key this resolver minted")
        n = int(length)
        if rest[n : n + 1] != ":":
            raise ValueError("not a scope key this resolver minted")
        tenant_id, user_id = rest[:n], rest[n + 1 :]
        if not tenant_id or not user_id:
            raise ValueError("not a scope key this resolver minted")
        return tenant_id, user_id

    async def resolve(
        self, grant: ConnectionGrant | None, *, store: ConnectionGrantStore, scope_key: str, connection_id: str
    ) -> str | None:
        """The person's Slack user token, refreshed first when it is about to expire; ``None`` —
        the panel's Disconnected, and no Slack tools this turn — when there is nothing usable.

        A grant written before the connection carried a token (the OpenID-only link) has none and
        is ``None`` until the person connects again; so is one whose recorded scopes no longer cover
        what this app declares (the app widened them in a redeploy). Neither is deleted: the link it
        sits beside still identifies the person to the channel, and Connect overwrites it.
        """
        if grant is None:
            return None
        data = grant.credential_data
        if not data.get("access_token"):
            logger.info("Slack connection for %s has no user token yet (linked before ADR 0177) — reconnect", scope_key)
            return None
        if missing := self._missing_scopes(data.get("scopes")):
            logger.warning(
                "Slack connection for %s lacks user scope(s) %s this app now declares — reconnect to grant them",
                scope_key,
                missing,
            )
            return None
        if not data.get("adoption_pending") and not self._expiring(grant.expires_at):
            return str(data["access_token"])
        async with self._lock_for(scope_key):
            # Double-checked: whoever held the lock may have rotated the token already.
            current = await store.get_grant(scope_key, connection_id)
            if current is None or not current.credential_data.get("access_token"):
                return None
            if current.credential_data.get("adoption_pending"):
                outcome = await self._finish_adoption(store=store, scope_key=scope_key, connection_id=connection_id)
                if outcome != "adopted":
                    return None
                current = await store.get_grant(scope_key, connection_id)
                return str(current.credential_data["access_token"]) if current is not None else None
            if not self._expiring(current.expires_at):
                return str(current.credential_data["access_token"])
            return await self._rotate(current, store=store, scope_key=scope_key, connection_id=connection_id)

    # --- Validatable ------------------------------------------------------------------------------

    def validate(self) -> None:
        """The boot check the connections extension runs. The OAuth client and the scope list were
        refused at construction if malformed; whether the channel was added is known only once it
        mounts, and a link without one says so on the first click (:meth:`_settings`)."""

    # --- Connectable ------------------------------------------------------------------------------

    async def begin_authorize(
        self, *, scope_key: str, connection_id: str, store: ConnectionGrantStore
    ) -> tuple[str, str]:
        settings = self._settings()
        state = secrets.token_urlsafe(32)
        params = {
            "client_id": self._client_id,
            # User scopes only: the bot's scopes were granted when the app was installed, and asking
            # for them again here would make every person who connects reinstall the bot.
            "user_scope": ",".join(self._scopes),
            "redirect_uri": settings.callback_url(),
            "state": state,
            # Pins the consent screen to the configured workspace; a person signed in to several
            # is not asked to pick, and the wrong one is refused at callback regardless.
            "team": settings.team_id,
        }
        return f"{SLACK_AUTHORIZE_URL}?{urlencode(params)}", state

    async def handle_callback(
        self, *, code: str | None, error: str | None, scope_key: str, connection_id: str, store: ConnectionGrantStore
    ) -> bool:
        if error or not code:
            logger.info("Slack connection declined for %s: %s", scope_key, error)
            return False
        runtime = self._runtime
        if runtime is None:
            raise GrantRefused("Slack is not running on this server yet — try again in a moment.")
        settings = self._settings()
        self.decode_scope_key(scope_key)  # refuses a key this resolver did not mint, before Slack is called

        try:
            payload = await self._api().call(
                "oauth.v2.access",
                client_id=self._client_id,
                client_secret=self._client_secret,
                code=code,
                grant_type="authorization_code",
                redirect_uri=settings.callback_url(),
            )
        except SlackCallError as exc:
            logger.warning("Slack code exchange failed for %s: %s", scope_key, exc.code)
            return False
        token = _user_token(payload, authed_user_only=True)
        team = str((payload.get("team") or {}).get("id") or "")
        slack_user = str((payload.get("authed_user") or {}).get("id") or "")
        if token is None or not team or not slack_user:
            logger.warning("Slack code exchange for %s carried no user token, team or user", scope_key)
            return False
        async with self._lock_for(scope_key):
            await self._keep_locked(
                runtime,
                settings,
                token,
                team=team,
                slack_user=slack_user,
                scope_key=scope_key,
                connection_id=connection_id,
                store=store,
            )
        logger.info("Slack account %s connected for %s", slack_subject(team, slack_user), scope_key)
        return True

    async def adopt(
        self,
        *,
        access_token: str,
        refresh_token: str | None,
        scope_key: str,
        connection_id: str,
        store: ConnectionGrantStore,
    ) -> AdoptOutcome:
        """Take over a user token this app's Slack OAuth client issued outside the connection.

        For an application moving to this connection from a Slack OAuth flow of its own, so the
        people who consented there are not asked again. The caller vouches for whom the token was
        issued to (``scope_key``, minted by :meth:`scope_key_for`) and has checked that the person
        holds the connection's scope and no grant yet. The token is rotated once — which proves it
        is live and this client's and names its scopes — then held to exactly what a consent is:
        the workspace, the declared user scopes and the identity seam's rule for the link.

        ``"adopted"``: the link and the grant are stored, and the token passed in is spent.
        ``"refused"``: it can never become this person's grant (revoked, another workspace, fewer
        scopes, a refused link, no refresh token to prove it with); whatever was issued is given
        back to Slack, and the person connects as anyone would. ``"retry"``: validation could not
        finish. Any rotated pair is retained as a pending credential, unavailable to tools until
        :meth:`resolve` finishes checking it. The caller retains the legacy row until adoption ends.
        """
        runtime = self._runtime
        if runtime is None:
            return "retry"
        self._settings()
        self.decode_scope_key(scope_key)
        if not access_token or not refresh_token:
            logger.info("Slack token for %s has no refresh token to prove it with — connect again", scope_key)
            return "refused"
        async with self._lock_for(scope_key):
            if await store.get_grant(scope_key, connection_id) is not None:
                return "refused"
            try:
                payload = await self._api().call(
                    "oauth.v2.access",
                    client_id=self._client_id,
                    client_secret=self._client_secret,
                    grant_type="refresh_token",
                    refresh_token=refresh_token,
                )
            except SlackCallError as exc:
                if exc.code in TERMINAL_REFRESH_ERRORS:
                    logger.info("Slack refused the token adopted for %s (%s) — connect again", scope_key, exc.code)
                    return "refused"
                logger.warning("Slack token adoption for %s failed (%s) — will retry", scope_key, exc.code)
                return "retry"
            token = _user_token(payload, authed_user_only=False)
            if token is None:
                logger.warning("Slack answered the adoption of %s without a user token", scope_key)
                return "refused"
            if not token["refresh_token"]:
                token["refresh_token"] = refresh_token
            # Rotation spent the legacy refresh token. Save its replacement before another
            # network call, but do not expose it as an authorized connection yet.
            await store.upsert_grant(
                scope_key=scope_key,
                connection_id=connection_id,
                credential_data={**token, "adoption_pending": True},
                expires_at=_expires_at(token["expires_in"]),
            )
            return await self._finish_adoption(store=store, scope_key=scope_key, connection_id=connection_id)

    async def _finish_adoption(
        self, *, store: ConnectionGrantStore, scope_key: str, connection_id: str
    ) -> AdoptOutcome:
        """Validate a saved rotation under the person's lock; transient failures leave it recoverable."""
        if self._runtime is None:
            return "retry"
        tenant_id, _ = self.decode_scope_key(scope_key)
        # Finishing adoption is a refresh of the saved row. Fence both its authorization
        # generation and revision, including a concurrent consent on another instance.
        store = ConnectionGrantStore(store.db, tenant_id=tenant_id, refresh_only=True)
        current = await store.get_grant(scope_key, connection_id)
        if current is None:
            return "refused"
        if not current.credential_data.get("adoption_pending"):
            return "adopted" if current.credential_data.get("access_token") else "refused"
        grant = current
        token = dict(grant.credential_data)
        try:
            if self._expiring(grant.expires_at):
                if await self._rotate(grant, store=store, scope_key=scope_key, connection_id=connection_id) is None:
                    return "retry"
                current = await store.get_grant(scope_key, connection_id)
                if current is None:
                    return "refused"
                grant = current
                token = dict(current.credential_data)
            # Keep the saved expiry: validation retries must not extend a token's lifetime.
            token["expires_at"] = grant.expires_at
            identity = await self._api(token["access_token"]).call("auth.test")
            team = str(identity.get("team_id") or "")
            slack_user = str(identity.get("user_id") or "")
            if not team or not slack_user:
                raise GrantRefused("Slack did not identify the token's workspace and user.")
            await self._keep_locked(
                self._runtime,
                self._settings(),
                token,
                team=team,
                slack_user=slack_user,
                scope_key=scope_key,
                connection_id=connection_id,
                store=store,
                preserve_on_failure=True,
            )
        except GrantRevoked:
            # A disconnect/reconnect won. Never replace or delete its newer grant.
            current = await store.get_grant(scope_key, connection_id)
            if current is not None and current.credential_data.get("access_token") == token["access_token"]:
                return "retry" if current.credential_data.get("adoption_pending") else "adopted"
            await self._revoke_quietly(token["access_token"])
            return "refused"
        except (SlackCallError, GrantRefused) as exc:
            if isinstance(exc, SlackCallError) and exc.code not in TERMINAL_REFRESH_ERRORS | {
                "account_inactive",
                "missing_scope",
            }:
                logger.warning("Slack token adoption for %s will retry: %s", scope_key, exc)
                return "retry"
            await self._revoke_quietly(token["access_token"])
            # A fenced replacement removes the rejected secret without deleting a newer consent.
            await store.upsert_grant(
                scope_key=scope_key,
                connection_id=connection_id,
                credential_data={"adoption_refused": True},
                expires_at=None,
            )
            logger.info("Slack token for %s was not adopted: %s", scope_key, exc)
            return "refused"
        except Exception:
            logger.exception("Slack token adoption for %s will retry from the saved rotation", scope_key)
            return "retry"
        logger.info("Slack token adopted as the connection grant of %s", scope_key)
        return "adopted"

    async def _keep_locked(
        self,
        runtime: AgentRuntime,
        settings: LinkWorkspace,
        token: dict[str, Any],
        *,
        team: str,
        slack_user: str,
        scope_key: str,
        connection_id: str,
        store: ConnectionGrantStore,
        preserve_on_failure: bool = False,
    ) -> None:
        """Link the Slack user and store the person's grant, or give the token back and refuse.

        What a consent and an adoption share: the workspace and scope checks, the identity seam's
        rule (its refusal relayed verbatim) and the grant written under the person's lock."""
        access_token = token["access_token"]
        tenant_id, user_id = self.decode_scope_key(scope_key)
        try:
            if team != settings.team_id:
                raise GrantRefused(
                    "That Slack account is in a different workspace than the one this project is connected to."
                )
            if missing := self._missing_scopes(token["scopes"]):
                raise GrantRefused(
                    "Slack granted fewer permissions than this project asks for (missing: "
                    + ", ".join(missing)
                    + "). Ask an administrator to add them to the Slack app's user scopes, then connect again."
                )
            email, verified = await self._address(access_token, slack_user)
            subject = slack_subject(team, slack_user)
            # A reconnect keeps the link it already had, whatever happens to this grant below.
            newly_linked = isinstance(await runtime.principal_for_identity(PROVIDER, subject), Absent)
            await runtime.link_identity(
                user_id=user_id,
                tenant_key=tenant_id,
                provider=PROVIDER,
                subject=subject,
                email=email,
                email_verified=verified,
            )
        except LinkRefused as refused:
            # The identity contributor wrote this for the person; the popup shows it verbatim.
            await self._revoke_quietly(access_token)
            raise GrantRefused(str(refused)) from refused
        except GrantRefused:
            # Slack issued a token this connection will not keep: give it back rather than leave a
            # live credential nobody holds.
            await self._revoke_quietly(access_token)
            raise
        except SlackCallError as exc:
            if not preserve_on_failure:
                await self._revoke_quietly(access_token)
                raise GrantRefused("Slack could not verify this account. Try connecting again.") from exc
            raise
        try:
            await store.upsert_grant(
                scope_key=scope_key,
                connection_id=connection_id,
                credential_data={
                    "team_id": team,
                    "slack_user_id": slack_user,
                    "access_token": access_token,
                    "refresh_token": token["refresh_token"],
                    "scopes": token["scopes"],
                    "linked_at": datetime.now(timezone.utc).isoformat(),
                },
                expires_at=token["expires_at"] if "expires_at" in token else _expires_at(token["expires_in"]),
            )
        except BaseException:
            # A consent's unrecorded token goes back; adoption's saved token remains recoverable.
            # Undo a new link because an unvalidated grant must not enable inbound messages.
            if not preserve_on_failure:
                await self._revoke_quietly(access_token)
            if newly_linked:
                try:
                    current = await store.get_grant(scope_key, connection_id) if preserve_on_failure else None
                    # Another instance may already have finished the same adoption or consent.
                    if current is None or current.credential_data.get("slack_user_id") != slack_user:
                        await runtime.unlink_identity(user_id=user_id, provider=PROVIDER)
                except Exception:
                    logger.exception("Slack: undoing the link of %s after its grant was not stored failed", scope_key)
            raise

    # --- Disconnectable ---------------------------------------------------------------------------

    async def on_disconnect(self, *, scope_key: str, connection_id: str, store: ConnectionGrantStore) -> None:
        if self._runtime is None:
            raise RuntimeError("the Slack account link is not attached yet; the link cannot be forgotten yet")
        _tenant, user_id = self.decode_scope_key(scope_key)
        forgotten = await self._runtime.unlink_identity(user_id=user_id, provider=PROVIDER)
        logger.info("Slack account link forgotten for %s (%d identities)", scope_key, forgotten)

    # --- rotation ---------------------------------------------------------------------------------

    async def _rotate(
        self, grant: ConnectionGrant, *, store: ConnectionGrantStore, scope_key: str, connection_id: str
    ) -> str | None:
        """Exchange the refresh token for a new pair and persist it; called under the person's lock
        on a grant just re-read. A refusal that can never succeed forgets the grant; a passing one
        (network, rate limit) keeps it and still hands out the old token while it is not yet past
        Slack's own expiry."""
        data = grant.credential_data
        still_valid = grant.expires_at is None or datetime.now(timezone.utc) < grant.expires_at
        refresh_token = data.get("refresh_token")
        if not refresh_token:
            return str(data["access_token"]) if still_valid else None
        try:
            payload = await self._api().call(
                "oauth.v2.access",
                client_id=self._client_id,
                client_secret=self._client_secret,
                grant_type="refresh_token",
                refresh_token=refresh_token,
            )
        except SlackCallError as exc:
            if exc.code in TERMINAL_REFRESH_ERRORS:
                await store.delete_grant(scope_key, connection_id)
                logger.warning(
                    "Slack refused to refresh the user token for %s (%s) — the grant is forgotten; reconnect",
                    scope_key,
                    exc.code,
                )
                return None
            logger.warning("Slack token refresh for %s failed (%s) — will retry on next use", scope_key, exc.code)
            return str(data["access_token"]) if still_valid else None
        token = _user_token(payload, authed_user_only=False)
        if token is None:
            logger.warning("Slack token refresh for %s answered without a user token", scope_key)
            return str(data["access_token"]) if still_valid else None
        await store.upsert_grant(
            scope_key=scope_key,
            connection_id=connection_id,
            credential_data={
                **data,
                "access_token": token["access_token"],
                # Rotation hands back a new refresh token every time; keep the old one only if a
                # response ever omits it, rather than writing a grant that can never refresh again.
                "refresh_token": token["refresh_token"] or refresh_token,
                "scopes": token["scopes"] or data.get("scopes"),
            },
            expires_at=_expires_at(token["expires_in"]),
        )
        return token["access_token"]

    @staticmethod
    def _expiring(expires_at: datetime | None) -> bool:
        return expires_at is not None and datetime.now(timezone.utc) >= expires_at - timedelta(seconds=REFRESH_BUFFER_S)

    def _lock_for(self, scope_key: str) -> asyncio.Lock:
        lock = self._locks.get(scope_key)
        if lock is None:
            lock = self._locks[scope_key] = asyncio.Lock()
        return lock

    def _missing_scopes(self, granted: Any) -> list[str]:
        held = set(granted) if isinstance(granted, list | tuple) else set()
        return [scope for scope in self._scopes if scope not in held]

    # --- Slack's side -----------------------------------------------------------------------------

    def _settings(self) -> LinkWorkspace:
        if self._settings_ is None:
            raise GrantRefused("Slack is not set up on this server yet — ask an administrator to configure it.")
        return self._settings_

    def _api(self, token: str | None = None) -> SlackWebApi:
        return SlackWebApi(token, http=self._http, timeout_s=self._timeout_s)

    async def _address(self, access_token: str, slack_user: str) -> tuple[str | None, bool]:
        """The person's Slack address and whether Slack confirmed it (``users.info``, which needs
        ``users:read.email``). Unknown is unverified: the identity seam then refuses, with its reason."""
        try:
            payload = await self._api(access_token).call("users.info", user=slack_user)
        except SlackCallError as exc:
            logger.warning("Slack users.info for the consenting user failed: %s", exc.code)
            raise
        user = payload.get("user") or {}
        email = (user.get("profile") or {}).get("email")
        return (str(email) if email else None), bool(user.get("is_email_confirmed"))

    async def _revoke_quietly(self, access_token: str) -> None:
        try:
            await self._api(access_token).call("auth.revoke")
        except SlackCallError as exc:
            logger.info("Slack auth.revoke of a refused token failed: %s", exc.code)


def _user_token(payload: dict[str, Any], *, authed_user_only: bool) -> dict[str, Any] | None:
    """The user token in an ``oauth.v2.access`` answer, normalized: ``access_token``,
    ``refresh_token`` (``None`` without rotation), ``expires_in`` (``None`` likewise) and ``scopes``.

    A code exchange carries it under ``authed_user`` (the top level is the bot's, when bot scopes
    were asked for — never here); a refresh of a user token answers at the top level."""
    source = payload.get("authed_user") or {}
    if not source.get("access_token") and not authed_user_only:
        source = payload
    access_token = source.get("access_token")
    if not access_token:
        return None
    raw_scope = source.get("scope")
    expires_in = source.get("expires_in")
    return {
        "access_token": str(access_token),
        "refresh_token": source.get("refresh_token") or None,
        "expires_in": int(expires_in) if expires_in else None,
        "scopes": [scope for scope in str(raw_scope).split(",") if scope] if raw_scope else [],
    }


def _expires_at(expires_in: int | None) -> datetime | None:
    """``None`` — never refreshed — for a token issued without rotation, which does not expire."""
    return datetime.now(timezone.utc) + timedelta(seconds=expires_in) if expires_in else None


def declared_links(runtime: AgentRuntime) -> list[ConnectionSpec]:
    """The connection specs of every account link declared on this server's connection catalog.

    Found through the runtime's own extension set — the connections extension is produced from the
    catalog, its ``source`` (ADR 0257) — rather than through a registry: the main file declares the
    connection and adds the channel, and nothing but the extension set they both end up in ties the
    two together. Two apps in one process (every test that builds two) therefore cannot cross-wire.
    An empty list means nobody can link from the panel here.
    """
    declared: list[ConnectionSpec] = []
    for extension in runtime.extensions.values():
        catalog = getattr(getattr(extension, "source", None), "connections", None)
        if not callable(catalog):
            continue
        declared.extend(spec for spec in catalog().values() if isinstance(spec.resolver, SlackAccountLink))
    return declared


def attach_runtime(runtime: AgentRuntime, settings: LinkWorkspace) -> list[ConnectionSpec]:
    """Hand the runtime and the channel's settings to every declared account link
    (:func:`declared_links`), and return their connection specs."""
    links = declared_links(runtime)
    for spec in links:
        if isinstance(spec.resolver, SlackAccountLink):
            spec.resolver.attach(runtime, settings)
    return links


def declare_connection(
    conns: Connections,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    user_scopes: Iterable[str] = DEFAULT_USER_SCOPES,
    tools: bool = True,
    restricted: bool = True,
    link: SlackAccountLink | None = None,
) -> SlackAccountLink:
    """Declare the Slack connection on an app's connections catalog — the one line a project adds
    beside ``add_channel(slack(...))``::

        from rb2.connections import connections
        from rb2.slack import declare_connection

        conns = connections()
        declare_connection(
            conns, client_id=os.environ["SLACK_CLIENT_ID"], client_secret=os.environ["SLACK_CLIENT_SECRET"]
        )
        app.use(conns)

    Connecting links the person's Slack account (what the channel knows them by) and grants a user
    token for ``user_scopes`` — read-only by default, ``LINK_USER_SCOPES`` always added. With
    ``tools`` (the default) the token unlocks the agent's Slack tools (:class:`SlackUserTools`, named
    ``slack__*``); ``tools=False`` keeps the connection to the link alone, its token unused.

    ``restricted`` (the default) gates the connection on the scope it derives from its id,
    ``connections:slack`` (ADR 0143), and the channel checks the same scope on every message, so an
    administrator's one grant decides whether a person may connect, whether their messages are
    answered and whether the agent may read Slack as them. ``restricted=False`` opens all three to
    anyone signed in. Pass ``link`` instead of the client to supply a resolver built elsewhere (a
    test's, with its own HTTP client); ``user_scopes`` is then the link's own.
    """
    if link is None:
        link = SlackAccountLink(client_id=client_id or "", client_secret=client_secret or "", user_scopes=user_scopes)
    elif client_id is not None or client_secret is not None:
        raise TypeError("declare_connection() takes client_id/client_secret or link=, not both")
    conns.add(
        CONNECTION_ID,
        display_name="Slack",
        description=(
            "Talk to this agent from Slack, and let it search and read Slack as you."
            if tools
            else "Talk to this agent from Slack — link the Slack account you will write from."
        ),
        resolver=link,
        # Without tools nothing but the panel consumes the token, which is what this says.
        credential_only=not tools,
        restricted=restricted,
    )
    if tools:
        conns.tools(CONNECTION_ID)(SlackUserTools)
    return link


#: The extension id :func:`account_link` installs under — beside the channel's own ``slack``.
ACCOUNT_LINK_EXTENSION_ID = "slack_account_link"


def account_link(workspace: SlackWorkspace) -> Extension:
    """Let people connect their Slack account from the web without the Slack channel::

        conns = connections()
        declare_connection(conns, client_id=..., client_secret=...)
        app.use(conns)
        app.use(account_link(SlackWorkspace(team_id="T0123")))

    At startup every account link declared on the connection catalog (:func:`declared_links`) is
    handed the runtime and ``workspace`` — what the channel's mount does when it is added. A person
    then connects in the connections panel; the same consent records the link and the user token the
    agent's Slack tools act with, and linking alone grants nothing (ADR 0177).

    With the channel added too, the channel's mount attaches the links first; this extension then only
    checks that both name the same workspace and refuses the boot when they do not, because one link
    cannot pin consent to two workspaces.
    """
    if not isinstance(workspace, SlackWorkspace):
        raise TypeError("account_link() takes a SlackWorkspace(team_id=...)")

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[None]:
        runtime = ctx.runtime
        if not isinstance(runtime, AgentRuntime):
            raise RuntimeError("account_link() needs a Ragbits runtime on the app")
        links = [spec.resolver for spec in declared_links(runtime) if isinstance(spec.resolver, SlackAccountLink)]
        if not links:
            logger.warning(
                "account_link() added with no Slack account link on the connection catalog — nobody can "
                "connect Slack (see rb2.slack.declare_connection)"
            )
        for link in links:
            if link.team_id is None:
                link.attach(runtime, workspace)
            elif link.team_id != workspace.team_id:
                raise ValueError(
                    f"the Slack channel trusts workspace {link.team_id!r} but account_link() names "
                    f"{workspace.team_id!r}; one account link serves one workspace"
                )
        yield

    return Extension(ACCOUNT_LINK_EXTENSION_ID, server=Server(lifespan=lifespan))
