"""``OAuth2Resolver`` — a generic, reusable ``CredentialResolver``/``Connectable`` for any 3-legged
OAuth2 provider, parameterized by a small ``OAuth2ProviderConfig``.

Google is the only provider that ships built in (``GOOGLE``), but nothing here is Google-specific:
adding Slack (or any other OAuth2 provider) as a *second* connection is one more ``OAuth2ProviderConfig``
plus one more ``OAuth2Resolver(provider=..., ...)`` — this module, the router, and the store never
change. The one Google-specific convenience is that ``client_id``/``client_secret`` default from
``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET`` (the same env vars the base login already uses) when
``provider is GOOGLE`` and none were passed explicitly — so a Google connection stays zero-config,
exactly like login. Any other provider has no base login to borrow credentials from, so it must pass
``client_id``/``client_secret`` itself.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlencode

import httpx
from rb2.auth.config import base_url, google_client_id, google_client_secret

from .base import ConnectionGrant
from .store import ConnectionGrantStore

logger = logging.getLogger(__name__)

_DEFAULT_TOKEN_TTL_SECONDS = 3600  # used if a token response omits expires_in


@dataclass(frozen=True)
class NormalizedToken:
    """A provider's token response, normalized to the one shape ``OAuth2Resolver`` needs."""

    access_token: str
    refresh_token: str | None
    token_type: str
    expires_in: int
    scopes: list[str]


@dataclass(frozen=True)
class OAuth2ProviderConfig:
    """Just enough to drive a 3-legged OAuth2 flow: where to send the user, where to exchange the
    code, and how to read that provider's token response shape (they're not all flat/identical —
    e.g. Slack nests a bot token differently than Google's top-level fields)."""

    name: str
    authorize_url: str
    token_url: str
    parse_token_response: Callable[[dict], NormalizedToken]


def _parse_google_token(payload: dict) -> NormalizedToken:
    return NormalizedToken(
        access_token=payload["access_token"],
        refresh_token=payload.get("refresh_token"),
        token_type=payload.get("token_type", "Bearer"),
        expires_in=int(payload.get("expires_in", _DEFAULT_TOKEN_TTL_SECONDS)),
        scopes=str(payload.get("scope", "")).split(),
    )


GOOGLE = OAuth2ProviderConfig(
    name="google",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    parse_token_response=_parse_google_token,
)


class OAuth2Resolver:
    """One connection's OAuth2 step-up flow: builds the authorize URL, exchanges the code (keeping
    the refresh token), and refreshes an expired access token — for whichever ``provider`` it's
    configured with."""

    def __init__(
        self,
        *,
        provider: OAuth2ProviderConfig,
        scopes: list[str],
        scope_kind: Literal["user", "tenant"] = "user",
        client_id: str | None = None,
        client_secret: str | None = None,
        redirect_uri: str | None = None,
    ) -> None:
        self._provider = provider
        self._scopes = list(scopes)
        self._scope_kind = scope_kind
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        return user_id if self._scope_kind == "user" else tenant_id

    # --- Validatable -----------------------------------------------------------------------------

    def validate(self) -> None:
        """Raise if client_id/client_secret can't be resolved — reuses ``_credentials()``'s own
        check rather than duplicating it, so this and the runtime authorize/callback path can never
        disagree about what counts as configured."""
        self._credentials()

    def _credentials(self) -> tuple[str, str]:
        client_id = self._client_id
        client_secret = self._client_secret
        if self._provider is GOOGLE:
            client_id = client_id or google_client_id()
            client_secret = client_secret or google_client_secret()
        if not client_id or not client_secret:
            raise RuntimeError(
                f"OAuth2Resolver for provider {self._provider.name!r} has no client_id/client_secret "
                "configured — pass them explicitly (only the built-in GOOGLE provider falls back to "
                "GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET)."
            )
        return client_id, client_secret

    def _redirect(self) -> str:
        return self._redirect_uri or f"{base_url().rstrip('/')}/api/connections/callback"

    # --- Connectable ---------------------------------------------------------------------------

    @staticmethod
    async def _existing_grant(
        store: ConnectionGrantStore, scope_key: str, connection_id: str
    ) -> ConnectionGrant | None:
        """The stored grant, or ``None`` — including when it is stored but **unreadable**.

        ``ConnectionGrantStore.get_grant`` raises if a credential cannot be decoded: the
        ``RAGBITS_CONNECTION_ENCRYPTION_KEY`` was rotated or removed, the ciphertext is corrupt, or the
        row predates encryption and carries no ``plain:``/``enc:`` prefix. Letting that propagate is
        what made such a grant *unrecoverable*: the panel degrades to "Disconnected" (it catches the
        failure), the user clicks Connect, and both the authorize and callback steps then blow up on
        the very row they are trying to replace — with no way back except deleting it by hand.

        A grant we cannot read is, for every purpose here, no grant. Saying so turns the dead end into
        self-healing: ``begin_authorize`` forces a fresh consent (so the provider returns a new refresh
        token) and ``handle_callback`` overwrites the unreadable row.
        """
        try:
            return await store.get_grant(scope_key, connection_id)
        except Exception:
            logger.warning(
                "Connection %s for %s has a stored grant that cannot be read (rotated encryption key, "
                "corrupt row?) — treating it as not connected so a reconnect can replace it",
                connection_id,
                scope_key,
                exc_info=True,
            )
            return None

    async def begin_authorize(
        self,
        *,
        scope_key: str,
        connection_id: str,
        store: ConnectionGrantStore,
    ) -> tuple[str, str]:
        """``prompt=consent`` is forced only when there is no usable refresh token yet (no prior
        grant, a grant missing one, or one we can no longer read) — otherwise the provider decides,
        avoiding a needless consent screen on reconnect. ``access_type=offline``/
        ``include_granted_scopes=true`` are Google params; harmless no-ops for providers that ignore
        unknown query params."""
        client_id, _ = self._credentials()
        existing = await self._existing_grant(store, scope_key, connection_id)
        force_consent = existing is None or not existing.credential_data.get("refresh_token")

        state = secrets.token_urlsafe(32)
        params = {
            "client_id": client_id,
            "redirect_uri": self._redirect(),
            "response_type": "code",
            "scope": " ".join(self._scopes),
            "state": state,
            "access_type": "offline",
            "include_granted_scopes": "true",
        }
        if force_consent:
            params["prompt"] = "consent"
        authorize_url = f"{self._provider.authorize_url}?{urlencode(params)}"
        return authorize_url, state

    async def handle_callback(
        self,
        *,
        code: str | None,
        error: str | None,
        scope_key: str,
        connection_id: str,
        store: ConnectionGrantStore,
    ) -> bool:
        if error or not code:
            logger.info("OAuth2 connection %s callback declined/failed for %s: %s", connection_id, scope_key, error)
            return False
        client_id, client_secret = self._credentials()
        token = await self._request_token(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._redirect(),
            }
        )
        if token is None:
            return False
        # A provider only returns a refresh token when it re-prompts for consent, which
        # `begin_authorize` deliberately avoids once one is already stored (Google omits it on every
        # subsequent grant). Keep the stored one rather than nulling it out, or reconnecting would
        # leave a grant that dies the moment its access token expires. An unreadable existing grant
        # yields None here, so this callback simply overwrites it — which is how a grant encrypted
        # under a rotated key heals itself.
        existing = await self._existing_grant(store, scope_key, connection_id)
        existing_refresh = existing.credential_data.get("refresh_token") if existing else None
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=token.expires_in)
        await store.upsert_grant(
            scope_key=scope_key,
            connection_id=connection_id,
            credential_data={
                "access_token": token.access_token,
                "refresh_token": token.refresh_token or existing_refresh,
                "token_type": token.token_type,
                "scopes": token.scopes or self._scopes,
            },
            expires_at=expires_at,
        )
        logger.info("Connection %s granted for %s", connection_id, scope_key)
        return True

    # --- CredentialResolver ---------------------------------------------------------------------

    async def resolve(
        self,
        grant: ConnectionGrant | None,
        *,
        store: ConnectionGrantStore,
        scope_key: str,
        connection_id: str,
    ) -> str | None:
        """A usable access token, refreshing and persisting first if it has expired. ``None`` when
        there's no grant, or it's expired and cannot be refreshed (no stored refresh token, or the
        refresh call failed — revoked). Callers must degrade gracefully, never raise.

        Not concurrency-safe across turns for a provider that *rotates* refresh tokens. Two turns for
        the same scope arriving on an expired grant each refresh and upsert independently; with
        Google that is merely wasteful (it does not rotate, so both write the same refresh token), but
        a rotating provider invalidates the loser's token mid-flight, so it would refresh into
        ``None`` and could overwrite the good grant — killing the connection until re-consent. Landing
        such a provider therefore requires making this read-modify-write atomic (a conditional upsert
        or ``SELECT ... FOR UPDATE`` on the grant row) — see @nb/task/0023.
        """
        if grant is None:
            return None
        if not grant.is_expired:
            return grant.credential_data.get("access_token")
        refresh_token = grant.credential_data.get("refresh_token")
        if not refresh_token:
            return None
        client_id, client_secret = self._credentials()
        token = await self._request_token(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }
        )
        if token is None:
            return None
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=token.expires_in)
        await store.upsert_grant(
            scope_key=scope_key,
            connection_id=connection_id,
            credential_data={
                "access_token": token.access_token,
                # A refresh doesn't always return a new refresh token (Google doesn't rotate it) —
                # keep the previously stored one rather than nulling it out.
                "refresh_token": token.refresh_token or refresh_token,
                "token_type": token.token_type,
                "scopes": grant.credential_data.get("scopes", self._scopes),
            },
            expires_at=expires_at,
        )
        return token.access_token

    async def _request_token(self, data: dict[str, str]) -> NormalizedToken | None:
        """Exchange with the token endpoint and let the *provider's* parser decide whether the
        response carries a usable token. Token response shapes are provider-specific (Google's is
        flat, Slack nests its bot token), so nothing here may test the payload for a top-level
        ``access_token`` — that is exactly what ``parse_token_response`` is for.

        ``None`` (logged) if the request failed, the parser rejected the body, or the parsed token
        carries no access token. ``parse_token_response`` is provider-supplied code running over an
        untrusted remote body, and neither ``handle_callback`` nor ``resolve`` may raise into the
        request/agent turn — so a parser blowing up is a rejected response, not an exception.
        """
        payload = await self._post_token_endpoint(data)
        if payload is None:
            return None
        try:
            token = self._provider.parse_token_response(payload)
        except Exception:
            logger.exception("%s token response (%s) could not be parsed", self._provider.name, data.get("grant_type"))
            return None
        if not token.access_token:
            logger.error("%s token response (%s) carried no access token", self._provider.name, data.get("grant_type"))
            return None
        return token

    async def _post_token_endpoint(self, data: dict[str, str]) -> dict | None:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    self._provider.token_url,
                    data=data,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            if response.status_code != 200:  # noqa: PLR2004
                logger.error(
                    "%s token request (%s) failed: HTTP %d — %s",
                    self._provider.name,
                    data.get("grant_type"),
                    response.status_code,
                    # Capped: usually error JSON, but a misbehaving provider could echo the
                    # secret-bearing request body — don't log it whole.
                    response.text[:500],
                )
                return None
            return response.json()
        except Exception:
            logger.exception("%s token request error (%s)", self._provider.name, data.get("grant_type"))
            return None
