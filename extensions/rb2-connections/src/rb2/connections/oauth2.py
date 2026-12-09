"""``OAuth2Resolver`` — a generic, reusable ``CredentialResolver``/``Connectable`` for any 3-legged
OAuth2 provider, parameterized by a small ``OAuth2ProviderConfig``.

Google and GitHub ship built in (``GOOGLE``, ``GITHUB``), and nothing here is specific to either:
adding Slack (or any other OAuth2 provider) as a *second* connection is one more ``OAuth2ProviderConfig``
plus one more ``OAuth2Resolver(provider=..., ...)`` — this module, the router, and the store never
change. The one Google-specific convenience is that ``client_id``/``client_secret`` default from
``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET`` (the same env vars the base login already uses) when
``provider is GOOGLE`` and none were passed explicitly — so a Google connection stays zero-config,
exactly like login. Any other provider has no base login to borrow credentials from, so it must pass
``client_id``/``client_secret`` itself.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from rb2.ext.config import base_url

from .base import BundleConnectable, ConnectionGrant, GrantRefused
from .config import google_client_id, google_client_secret
from .store import ConnectionGrantStore, GrantRefreshed

logger = logging.getLogger(__name__)

_DEFAULT_TOKEN_TTL_SECONDS = 3600  # used if a token response omits expires_in
#: How long a refused refresh waits, re-reading the grant, for a concurrent refresh that rotated the
#: refresh token to write its result: the pauses between reads, about 1.5 s in all.
_REFRESHED_MEANWHILE_WAITS = (0.0, 0.05, 0.1, 0.2, 0.4, 0.8)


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
    #: Extra headers of every token request, for a provider that answers in another format unless
    #: asked (GitHub answers form-encoded without ``Accept: application/json``).
    token_request_headers: Mapping[str, str] = field(default_factory=dict)
    #: Extra parameters of the authorize URL. Google's ``access_type=offline`` asks for a refresh token.
    authorize_params: Mapping[str, str] = field(default_factory=lambda: {"access_type": "offline"})
    #: The authorize URL parameter that shows the consent screen again, or None for a provider without
    #: one (GitHub documents only ``prompt=select_account``).
    consent_prompt: tuple[str, str] | None = ("prompt", "consent")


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


def _parse_github_token(payload: dict) -> NormalizedToken:
    """GitHub's token response. GitHub reports a refused exchange as HTTP 200 with an ``error``.

    A GitHub App's user token reports no ``scope`` (its permissions are the App's), so the scope
    list is empty, which declares nothing missing. Its refresh token is replaced on every refresh.
    """
    if error := payload.get("error"):
        raise ValueError(f"GitHub refused the token request: {error}")
    return NormalizedToken(
        access_token=payload["access_token"],
        refresh_token=payload.get("refresh_token"),
        token_type=payload.get("token_type", "bearer"),
        expires_in=int(payload.get("expires_in", _DEFAULT_TOKEN_TTL_SECONDS)),
        scopes=str(payload.get("scope", "")).replace(",", " ").split(),
    )


#: A GitHub App's user authorization (or an OAuth App's). For a GitHub App the token reaches only the
#: organizations the App is installed on, and declares no scopes: pass ``scopes=[]``.
GITHUB = OAuth2ProviderConfig(
    name="github",
    authorize_url="https://github.com/login/oauth/authorize",
    token_url="https://github.com/login/oauth/access_token",
    parse_token_response=_parse_github_token,
    token_request_headers={"Accept": "application/json"},
    # GitHub Apps take no scopes, and GitHub documents neither `access_type` nor `prompt=consent`.
    authorize_params={},
    consent_prompt=None,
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
        #: Which (connection, missing-scope-set) pairs have already been reported at WARNING — see
        #: :meth:`_warn_missing_once` for why the key is not the user.
        self._warned_missing: set[tuple[str, frozenset[str]]] = set()

    @property
    def scope_kind(self) -> Literal["user", "tenant"]:
        """Whether a grant is one user's (``user``) or the whole tenant's (``tenant``)."""
        return self._scope_kind

    @property
    def credential_scope(self) -> Literal["account", "shared"]:
        """A per-user grant is one account's own; a tenant-wide one is shared."""
        return "shared" if self._scope_kind == "tenant" else "account"

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        """The grant key for this identity — **tenant-qualified** when the scope is per-user.

        A bare ``user_id`` is not a globally unique identity. Google login supplies one (the `sub`
        claim), but an embed token is minted from whatever ``user_id`` the host app sends
        (``rb2.auth``'s embed-token request constrains nothing), so two tenants embedding the
        widget can each mint ``"alice"`` — and with the grant keyed on ``user_id`` alone, the second
        tenant's ``alice`` reads, refreshes and deletes the first tenant's OAuth access token. The
        tenant has to be *in* the key; checking it somewhere else would leave the key itself
        ambiguous, and the key is what the store looks rows up by.

        **Length-prefixed, because a plain separator is not enough.** The host supplies *both* halves
        on the embed path (``EmbedTokenRequest`` takes ``user_id`` and ``tenant_key``), so a bare
        ``f"{tenant}|{user}"`` is forgeable: ``("a|b", "alice")`` and ``("a", "b|alice")`` produce
        one identical string, and the collision is back with an extra step. Encoding the tenant's
        length first makes the split unambiguous for *any* content in either half — no escaping, no
        reserved character, nothing to reason about at the storage layer.

        (``keys.pack_key`` does escape ``0x00`` inside a key component, but that happens to the
        finished string on its way to disk — far too late to separate two identities that already
        collapsed into one value here.)

        Empty when either half is missing, because a half-identified caller is not an identity — the
        callers already treat ``""`` as "not connected" (``router._scope_key`` 401s,
        ``tools._credential_for`` degrades). A tenant-scoped connection is unaffected: the tenant
        *is* the whole identity there.
        """
        if self._scope_kind == "tenant":
            return tenant_id
        if not user_id or not tenant_id:
            return ""
        return f"{len(tenant_id)}:{tenant_id}:{user_id}"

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
        grant, a grant missing one, one we can no longer read, or one that no longer covers the
        declared scopes) — otherwise the provider decides, avoiding a needless consent screen on
        reconnect. ``access_type=offline`` is a Google param; a harmless no-op for providers that
        ignore unknown query params.

        **Only this connection's scopes are requested — never ``include_granted_scopes=true``.**
        Google's incremental authorization folds every scope the user ever granted *this OAuth
        client* into the new grant, and the consent screen lists the union. One client is routinely
        shared — by the three connections here, by the login, and by any other application an
        operator registered on it — so a user connecting Calendar was shown, and re-approved, Drive,
        Gmail and whatever a sibling app had asked for, which is the opposite of what a
        per-capability Connect button promises. Without it the screen names this connection's scopes
        and nothing else, and the stored token reaches no further than the panel says it does; the
        other connections keep their own grants, stored per ``connection_id``, untouched.

        **A scope-short grant must force consent**, and that is not the same question as "is there a
        refresh token". :meth:`resolve` answers ``None`` for such a grant so the panel reads
        Disconnected, and Connect is the route back it points the user down — but the row is still
        there, still holding a refresh token, so without this clause the reconnect would ask for the
        same scopes with no ``prompt``, and whether the user is ever re-prompted would be the
        provider's decision rather than ours. Google happens to re-prompt for a scope it has not
        granted; a provider that instead replies from its existing consent would hand back the same
        short token, ``_require_granted_scopes`` would refuse it again, and Connect would be a button
        that can only ever fail. Asking for consent costs one screen; not asking risks a dead end.
        """
        client_id, _ = self._credentials()
        existing = await self._existing_grant(store, scope_key, connection_id)
        force_consent = (
            existing is None
            or not existing.credential_data.get("refresh_token")
            or bool(self._missing_scopes(existing.credential_data.get("scopes")))
        )

        return self._authorize_url(client_id, scopes=self._scopes, force_consent=force_consent)

    def _authorize_url(self, client_id: str, *, scopes: list[str], force_consent: bool) -> tuple[str, str]:
        state = secrets.token_urlsafe(32)
        params = {
            "client_id": client_id,
            "redirect_uri": self._redirect(),
            "response_type": "code",
            **({"scope": " ".join(scopes)} if scopes else {}),
            "state": state,
            **self._provider.authorize_params,
        }
        if force_consent and self._provider.consent_prompt is not None:
            name, value = self._provider.consent_prompt
            params[name] = value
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
        self._require_granted_scopes(token, connection_id, scope_key)
        await self._store_consented(token, scope_key=scope_key, connection_id=connection_id, store=store)
        return True

    async def _store_consented(
        self, token: NormalizedToken, *, scope_key: str, connection_id: str, store: ConnectionGrantStore
    ) -> None:
        """Write the grant a consent screen just produced, over whatever this connection held."""
        # A provider only returns a refresh token when it re-prompts for consent, which
        # `begin_authorize` deliberately avoids once one is already stored (Google omits it on every
        # subsequent grant). Keep the stored one rather than nulling it out, or reconnecting would
        # leave a grant that dies the moment its access token expires. An unreadable existing grant
        # yields None here, so this callback simply overwrites it — which is how a grant encrypted
        # under a rotated key heals itself.
        existing = await self._existing_grant(store, scope_key, connection_id)
        existing_refresh = existing.credential_data.get("refresh_token") if existing else None
        existing_scopes = existing.credential_data.get("scopes") if existing else None
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=token.expires_in)
        await store.upsert_grant(
            scope_key=scope_key,
            connection_id=connection_id,
            credential_data={
                "access_token": token.access_token,
                "refresh_token": token.refresh_token or existing_refresh,
                "token_type": token.token_type,
                # Only ever what a provider actually reported, never what this app asked for.
                # Falling back to `self._scopes` would record "the user granted everything declared"
                # on the word of a provider that said nothing — and `resolve`'s scope check would
                # then read that invention back as fact and pass forever, which is precisely the
                # 403-with-no-explanation the check exists to catch. `None` is the honest answer;
                # `_missing_scopes` already treats unreported as "cannot tell", so it degrades to the
                # same permissive behaviour without laundering a guess into a record.
                "scopes": token.scopes or existing_scopes,
            },
            expires_at=expires_at,
        )
        logger.info("Connection %s granted for %s", connection_id, scope_key)

    # --- BundleConnectable ---------------------------------------------------------------------

    def bundle_key(self) -> str:
        """Same provider, same client, same kind of scope key: one authorization server that will
        take one request for the union of scopes and answer with one token, stored under one key.
        Anything else is a different consent screen, whatever the provider's name."""
        client_id, _ = self._credentials()
        return f"oauth2:{self._provider.name}:{client_id}:{self._scope_kind}"

    def _bundle_members(self, members: Mapping[str, BundleConnectable]) -> dict[str, OAuth2Resolver]:
        """``members`` narrowed to what this resolver can merge with, or a ``TypeError``.

        The router groups by :meth:`bundle_key`, so a mismatch here is a bug in whoever built the
        group, not a runtime condition to degrade around — and a consent screen that silently
        dropped a member would report a connection the user never approved.
        """
        key = self.bundle_key()
        narrowed: dict[str, OAuth2Resolver] = {}
        for connection_id, resolver in members.items():
            if not isinstance(resolver, OAuth2Resolver) or resolver.bundle_key() != key:
                raise TypeError(f"connection {connection_id!r} cannot share a consent screen with {key}")
            narrowed[connection_id] = resolver
        return narrowed

    async def begin_bundle_authorize(
        self,
        *,
        members: Mapping[str, BundleConnectable],
        scope_key: str,
        store: ConnectionGrantStore,
    ) -> tuple[str, str]:
        """One authorize URL for the union of every member's scopes, in member order.

        Consent is always forced. A bundle is asked for when several connections are *not* yet
        connected, so there is no refresh token to spare the user a screen for; and the one token
        that comes back is stored once per member, each of which needs the refresh token only a
        consent screen returns.
        """
        client_id, _ = self._credentials()
        scopes: list[str] = []
        for resolver in self._bundle_members(members).values():
            scopes.extend(scope for scope in resolver._scopes if scope not in scopes)
        return self._authorize_url(client_id, scopes=scopes, force_consent=True)

    async def handle_bundle_callback(
        self,
        *,
        code: str | None,
        error: str | None,
        members: Mapping[str, BundleConnectable],
        scope_key: str,
        store: ConnectionGrantStore,
    ) -> dict[str, bool]:
        """Exchange the one code, then store the token as a grant for each member it covers.

        Partial consent is **per member, not refused** — the opposite of :meth:`handle_callback`,
        deliberately. A single connection whose screen was narrowed cannot work, so refusing it is
        the only honest answer; a merged screen where the user unticked Gmail still fully covers
        Calendar and Drive, and refusing all three because one was declined would punish exactly
        the choice the screen offered. The members the token covers connect; the rest are reported
        ``False`` and keep their own Connect button, which asks for their scopes alone.

        Every member's grant carries the same refresh token, and at the provider that token spans
        the union of scopes. Disconnecting one member forgets its row — the framework then builds
        none of its tools — but does not narrow the token the others hold; that is the local-only
        disconnect the single flow already has, one token wider.
        """
        narrowed = self._bundle_members(members)
        if error or not code:
            logger.info("OAuth2 bundle callback declined/failed for %s: %s", scope_key, error)
            return dict.fromkeys(narrowed, False)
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
            return dict.fromkeys(narrowed, False)
        granted: dict[str, bool] = {}
        for connection_id, resolver in narrowed.items():
            if missing := resolver._missing_scopes(token.scopes):
                logger.info(
                    "Connection %s left out of a merged consent for %s: missing %s", connection_id, scope_key, missing
                )
                granted[connection_id] = False
                continue
            await resolver._store_consented(token, scope_key=scope_key, connection_id=connection_id, store=store)
            granted[connection_id] = True
        return granted

    def _missing_scopes(self, granted: Any) -> list[str]:
        """Declared scopes ``granted`` does not cover — the one rule all three scope checks share.

        **Answers "nothing missing" whenever no scope list was reported at all.** A provider that
        omits the field yields an empty list (``_parse_google_token`` reads ``payload.get("scope",
        "")``), and a grant row written before this package stored scopes has no ``scopes`` key —
        reading either as "granted nothing" would disconnect every working connection on a provider
        that does not echo scopes, and every legacy row, which is a far worse failure than the one
        being guarded. A *superset* is accepted: a provider may report more than was asked for (a
        scope implied by another, or one granted earlier on the same client), and more is not less.

        Takes ``Any`` rather than a sequence type on purpose. One side of this is
        ``grant.credential_data``, which is whatever JSON the row holds, and a bare ``str`` satisfies
        ``Sequence[str]`` while iterating as *characters* — a scalar ``"…/calendar.events"`` would
        subtract five letters from the declared set and report every scope missing, disconnecting
        everyone. Anything that is not a list/tuple/set of strings is treated as unreported, which is
        the same degradation the legacy-row case already gets.

        Exact string membership, so a provider returning scope names in a different form than it
        accepts them (an alias, a short name) must normalise in its ``parse_token_response``.
        ``GOOGLE`` returns the same full URLs it was asked for.
        """
        if not granted:  # absent, empty, or None — nothing was reported
            return []
        if not isinstance(granted, list | tuple | set) or not all(isinstance(scope, str) for scope in granted):
            return []
        return sorted(set(self._scopes) - set(granted))

    def _warn_missing_once(self, connection_id: str, scope_key: str, missing: list[str], detail: str) -> None:
        """Report a scope shortfall at WARNING **once**, and at DEBUG every time.

        :meth:`resolve` is on the polling path — the connections panel asks it every few seconds, and
        every turn asks it again — so a warning logged unconditionally there is not a warning, it is
        a stream. One user with a grant that predates a newly declared scope produced roughly seven
        WARNINGs a minute, forever, until they reconnected; mid-migration that is every user at once,
        and it buries every real warning in the log.

        **Keyed on the connection and the missing set, deliberately not on the user.** What an
        operator can act on is a fact about the *app's configuration* — "google-drive now declares
        cloud-platform and stored grants lack it" — and that sentence is identical for the first user
        and the ten-thousandth. Keying on ``scope_key`` would also grow this set once per affected
        user with nothing bounding it, which is the accumulation ``MAX_REFUSED_TRACKED`` exists to
        prevent over in the ragbits adapter. Keyed this way the set is bounded by *configuration*: at
        most one entry per distinct subset of the connection's declared scopes, which is one or two
        in practice. That is why there is no cap here — the bound is structural, not a guess.

        The per-user detail is not lost, only demoted: the DEBUG line below carries the ``scope_key``
        and fires on every call, so investigating one user's connection still works.
        """
        logger.debug("Connection %s for %s: %s (missing %s)", connection_id, scope_key, detail, missing)
        key = (connection_id, frozenset(missing))
        if key in self._warned_missing:
            return
        self._warned_missing.add(key)
        logger.warning(
            "Connection %s is missing %s for at least one stored grant — %s. Treating those grants as "
            "not connected so a reconnect can re-consent; further occurrences are logged at DEBUG.",
            connection_id,
            missing,
            detail,
        )

    def _require_granted_scopes(self, token: NormalizedToken, connection_id: str, scope_key: str) -> None:
        """Refuse a consent screen the user narrowed — before it becomes a stored grant.

        A provider may hand back fewer scopes than were asked for: Google's consent screen lets a
        user untick individual permissions and still approve. Storing that credential is the failure
        this guards — the panel would report connected, every tool on the class would be published to
        the model, and each one would 403 at call time with nothing anywhere explaining why.

        This is the *consent* half of the rule. It cannot be the whole of it, because a grant can
        stop covering the declared scopes long after consent — see :meth:`resolve`, which carries the
        other half.
        """
        missing = self._missing_scopes(token.scopes)
        if not missing:
            return
        logger.warning(
            "Connection %s refused for %s: granted scopes %s are missing %s",
            connection_id,
            scope_key,
            sorted(token.scopes),
            missing,
        )
        raise GrantRefused(
            f"This connection needs permission for {', '.join(missing)}, which was not granted. "
            "Click Connect again and approve every requested permission."
        )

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
        there's no grant, it no longer covers the declared scopes, or it's expired and cannot be
        refreshed (no stored refresh token, or the refresh call failed — revoked). Callers must
        degrade gracefully, never raise.

        **Scope is re-checked here, not only at consent.** ``handle_callback`` validates the consent
        screen, but a grant stops covering ``self._scopes`` in two ways that never pass through it:
        the application *widens* its declared scopes in a redeploy (every existing grant is now
        short, and nothing will ever re-prompt for it), or the user narrows access at the provider
        afterwards (the refresh still succeeds, for less). Both end in the failure the consent guard
        exists to prevent — a panel reporting connected over tools that 403 with nothing explaining
        why — just arriving by a different route.

        A shortfall degrades to ``None`` rather than raising, because this contract forbids raising
        and because ``None`` is already wired to the outcome we want: the panel reads Disconnected,
        Connect forces fresh consent (``begin_authorize`` sees no usable grant), and
        ``_require_granted_scopes`` validates the result. The same self-healing shape as an
        unreadable row in :meth:`_existing_grant`.

        The cost, accepted deliberately: widening an app's declared scopes flips every existing user
        to Disconnected until each reconnects once. That is a visible, recoverable prompt in place of
        silent 403s.

        **Safe for a provider that rotates refresh tokens.** Two turns arriving on one expired
        grant may both refresh. The store writes a refresh only while the row is the version it read
        (a compare-and-set, no lock held across the network), so the second writer loses with
        :class:`GrantRefreshed` and never overwrites the first one's newer tokens. A loser, or a
        refresh the provider refused because the other one had already rotated the token, reads the
        grant again and answers with the token written meanwhile. A failed refresh writes nothing.
        """
        if grant is None:
            return None
        if missing := self._missing_scopes(grant.credential_data.get("scopes")):
            self._warn_missing_once(
                connection_id, scope_key, missing, "the grant was stored before this app declared them"
            )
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
            # Perhaps refused because a concurrent refresh rotated this refresh token: its result is
            # on its way to the store.
            return await self._refreshed_meanwhile(
                grant, store=store, scope_key=scope_key, connection_id=connection_id, waits=_REFRESHED_MEANWHILE_WAITS
            )
        if missing := self._missing_scopes(token.scopes):
            # Access was narrowed at the provider after consent: the refresh still succeeds, for
            # less. Not persisted — the stored grant stays as it was, so the next attempt reaches the
            # same answer instead of a half-written one, and the user's route back is Connect.
            self._warn_missing_once(
                connection_id, scope_key, missing, "the refresh came back without them (narrowed or revoked upstream)"
            )
            return None
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=token.expires_in)
        try:
            await self._write_refreshed(token, grant, refresh_token, expires_at, store, scope_key, connection_id)
        except GrantRefreshed:
            return await self._refreshed_meanwhile(grant, store=store, scope_key=scope_key, connection_id=connection_id)
        return token.access_token

    @staticmethod
    async def _refreshed_meanwhile(
        stale: ConnectionGrant,
        *,
        store: ConnectionGrantStore,
        scope_key: str,
        connection_id: str,
        waits: tuple[float, ...] = (0.0,),
    ) -> str | None:
        """The access token another refresh of ``stale`` wrote while this one ran, or ``None``.

        Reads the grant after each pause of ``waits``. Only a live grant with another access token
        counts: a revoked grant is gone, and one still holding ``stale``'s token has not been renewed.
        """
        for pause in waits:
            await asyncio.sleep(pause)
            current = await store.get_grant(scope_key, connection_id)
            if current is None:
                return None
            token = current.credential_data.get("access_token")
            if not current.is_expired and token and token != stale.credential_data.get("access_token"):
                return token
        return None

    @staticmethod
    async def _write_refreshed(  # noqa: PLR0913 — one refresh, field by field
        token: NormalizedToken,
        grant: ConnectionGrant,
        refresh_token: str,
        expires_at: datetime,
        store: ConnectionGrantStore,
        scope_key: str,
        connection_id: str,
    ) -> None:
        """Persist a refreshed token over ``grant``; raises :class:`GrantRefreshed` when another refresh won."""
        await store.upsert_grant(
            scope_key=scope_key,
            connection_id=connection_id,
            credential_data={
                "access_token": token.access_token,
                # A refresh doesn't always return a new refresh token (Google doesn't rotate it) —
                # keep the previously stored one rather than nulling it out.
                "refresh_token": token.refresh_token or refresh_token,
                "token_type": token.token_type,
                # What the provider just reported wins over the stored list: it is the newer answer
                # about the same grant, and the check above has already confirmed it covers what
                # this app declares. Falling back keeps a provider that reports nothing from
                # erasing a record we do have — but it stops at the record, never reaching for
                # `self._scopes`, for the reason spelled out in `handle_callback`.
                "scopes": token.scopes or grant.credential_data.get("scopes"),
            },
            expires_at=expires_at,
        )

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
                    headers={
                        **self._provider.token_request_headers,
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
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
