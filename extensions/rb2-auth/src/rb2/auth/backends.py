"""The OAuth2 authentication backend every redirect issuer shares, backed by embedded rb2-db sessions.

From the ``feature/google-sso`` exploration branch — framework-agnostic, no FastAPI imports. Deltas
from that source: the ``session_store`` constructor arg is now typed as ``AuthSessionStore`` (the
rb2-db rewrite, see ``session_store.py``); ``authenticate_with_claims`` computes
``User.metadata["tenant_key"]`` right after resolving the user — by asking the *provider*, whose
rule it is (:meth:`~rb2.auth.providers.OAuth2Provider.tenant_key_for`); it used to be the hosted-domain
claim (``hd``) when present, else the user's own id, so tenant scoping is decided once, at
authentication time, never re-derived from a possibly-stale claim later; and a new ``AuthConfig``
dataclass holds the backend's static configuration for ``app.state``, building a fresh
``OAuth2AuthenticationBackend`` per request over the process-wide :class:`rb2.db.Database`
(see :meth:`AuthConfig.backend`).
"""

import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from rb2.db import Database

from .config import ADMIN_ROLE
from .credentials import mask_email
from .groups import GROUPS_KNOWN_KEY, GroupRoles
from .providers import OAuth2Provider, claim_is_true, resolve_user
from .session_store import AccountLinkRequired, AddressSuperseded, AuthSessionStore, UnverifiedIdentity
from .types import AuthenticationResponse, Session, SignInRefused, User

logger = logging.getLogger(__name__)

__all__ = ["AuthConfig", "GroupResolver", "OAuth2AuthenticationBackend", "new_session"]

#: Where a signed-in user's groups come from, asked once per sign-in with the user the factory built.
#: An issuer's own directory answers it (``rb2.auth_google.google_groups``); without one, groups
#: stay whatever the factory set.
GroupResolver = Callable[[User], Awaitable[list[str]]]


def new_session(
    user: User, *, provider: str, expiry_hours: int, oauth_token: str = "", token_type: str = "Bearer"
) -> Session:
    """A fresh, unsaved :class:`Session` for ``user``.

    Shared by every way in, and that is the point: the cookie a caller ends up holding, the lifetime
    it has, and the row ``get_principal`` later reads must not depend on which provider issued it.
    When those drifted they drifted quietly — a session that authenticates but expires on a
    different schedule looks fine until the day it doesn't.

    ``oauth_token`` defaults to empty because no provider here stores a live upstream token (see the
    note in :meth:`OAuth2AuthenticationBackend.authenticate_with_claims`); the local password provider
    has none to store at all.
    """
    now = datetime.now(timezone.utc)
    return Session(
        session_id=secrets.token_urlsafe(32),
        user=user,
        provider=provider,
        oauth_token=oauth_token,
        token_type=token_type,
        created_at=now,
        expires_at=now + timedelta(hours=expiry_hours),
    )


#: What is scrubbed from an issuer's error body before it reaches a log, beyond the client secret
#: itself: the parameters an echoed request would carry.
_SECRET_PARAMS = ("client_secret", "code", "refresh_token", "access_token", "id_token")


def _redacted(body: str, *secrets: str, limit: int = 500) -> str:
    """An issuer's error body, safe to log.

    Two passes, because either alone leaves a hole: the literal secrets this client holds are
    replaced wherever they appear (an echoed request body, a quoted error), and any
    ``<param>=<value>`` pair naming a credential is blanked (the issuer may echo a *different*
    client's, or a code we would rather not keep). Truncation happens last, so a secret near the
    end cannot survive by being cut in half.
    """
    for secret in secrets:
        if secret:
            body = body.replace(secret, "[redacted]")
    for param in _SECRET_PARAMS:
        # form-encoded (`client_secret=...`) and JSON (`"client_secret": "..."`), because an issuer
        # echoes the request in whichever shape it happens to speak.
        body = re.sub(rf"({param}=)[^&\s\"',}}]+", r"\1[redacted]", body, flags=re.IGNORECASE)
        body = re.sub(rf'("{param}"\s*:\s*")[^"]*"', r'\1[redacted]"', body, flags=re.IGNORECASE)
    return body[:limit]


class OAuth2AuthenticationBackend:
    """The OAuth2 authentication backend every redirect issuer shares, backed by rb2-db sessions."""

    def __init__(
        self,
        session_store: AuthSessionStore,
        provider: OAuth2Provider,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        session_expiry_hours: int = 24,
        groups_for: GroupResolver | None = None,
    ) -> None:
        self.session_store = session_store
        self.provider = provider
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri.rstrip("/")
        self.session_expiry_hours = session_expiry_hours
        self.groups_for = groups_for

    def authorize_url_for(self, state: str, code_challenge: str | None = None, nonce: str | None = None) -> str:
        """The issuer URL to send a browser to, carrying ``state`` for the callback to check.

        Takes the state rather than minting one, because who owns the CSRF token is a decision:
        generating it, persisting it and consuming it exactly once are the same three steps for
        every redirect provider and they are a security property, so they belong to one caller
        (the router) rather than to each provider. :meth:`generate_authorize_url` keeps the
        mint-and-return shape for callers that want it.
        """
        params: dict[str, str] = {
            **self.provider.authorize_params,
            # After the provider's own, so nothing it declares can displace the parameters that
            # *are* the request — the client being asked for, where the answer comes back, and the
            # state that pairs the two.
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": self.provider.scope,
            "state": state,
        }
        if code_challenge:
            # PKCE (RFC 7636), S256 only: `plain` puts the verifier itself in the URL, which is the
            # thing PKCE exists to keep out of it.
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        if nonce:
            # OIDC Core §3.1.2.1. Unlike the verifier this one travels in the clear, because it is
            # not a secret: the issuer has to copy it into the ID token for the callback to compare,
            # and what makes it binding is that the *stored* copy never left this server (ADR 0072).
            params["nonce"] = nonce
        # ``&`` when the endpoint already carries a query, not always ``?``. Every value below is
        # escaped, but the base is the issuer's own: an ``authorization_endpoint`` published as
        # ``https://idp.example/auth?realm=corp`` — the shape Keycloak-style deployments serve —
        # would otherwise become ``...?realm=corp?response_type=code``, where ``response_type`` is
        # read as part of ``realm``'s value and the request is malformed.
        separator = "&" if urlsplit(self.provider.authorize_url).query else "?"
        return f"{self.provider.authorize_url}{separator}{urlencode(params)}"

    def generate_authorize_url(self) -> tuple[str, str]:
        """Return (authorize_url, state). Caller must persist the state before redirecting."""
        state = secrets.token_urlsafe(32)
        return self.authorize_url_for(state), state

    async def exchange_code_for_id_token(self, code: str, code_verifier: str | None = None) -> str | None:
        """Redeem ``code`` for the issuer's ID token, authenticating this client the way it asked to be.

        Only the ``id_token`` is read out of the response: it is the issuer's *signed* statement
        about who signed in, and identity comes from it (ADR 0072). The ``access_token`` beside it is
        a bearer for the issuer's own APIs, which no ID-token flow here presents — so it is not
        returned, and cannot be persisted or logged by accident. ``None`` for a failed exchange *and*
        for a response with no token in it: OIDC Core §3.1.3.3 makes ``id_token`` REQUIRED, so its
        absence is a broken exchange, not a different kind of success.
        """
        return self._token_field(await self._redeem(code, code_verifier), "id_token")

    async def exchange_code_for_access_token(self, code: str, code_verifier: str | None = None) -> str | None:
        """Redeem ``code`` for an access token, for an issuer that mints no ID token (ADR 0165).

        The token is the caller's to present to the issuer's own API *during this sign-in* and then
        drop — it is never handed to :meth:`authenticate_with_claims`, so it cannot reach a session
        row. Asking for this on an issuer that does mint an ID token would be reading identity off
        an unsigned API answer when a signed one is on offer, which ADR 0072 rules out.
        """
        if self.provider.jwks_url:
            raise ValueError(f"provider {self.provider.name!r} mints ID tokens; identity must come from one")
        body = await self._redeem(code, code_verifier)
        token = self._token_field(body, "access_token")
        if token is None and body is not None:
            # GitHub answers a refused code with HTTP 200 and an `error` field, which the status
            # check in `_redeem` cannot see.
            logger.error("Token exchange answered no access token: %s", body.get("error", "no error named"))
        return token

    @staticmethod
    def _token_field(body: dict[str, Any] | None, field: str) -> str | None:
        value = body.get(field) if body is not None else None
        return value if isinstance(value, str) and value else None

    async def _redeem(self, code: str, code_verifier: str | None) -> dict[str, Any] | None:
        """The token endpoint's JSON answer to ``code``, or ``None`` for a failed exchange.

        ``code_verifier`` is presented only when the authorization request carried its challenge —
        sending one for a flow that had none is a request an issuer is entitled to refuse. It is
        orthogonal to how the *client* authenticates: PKCE proves the redemption comes from the
        browser that started the flow, the secret proves it comes from this server, and a
        confidential client sends both.

        ``client_id`` stays in the form under either method: required there for ``body``, and under
        ``basic`` redundant but harmless — issuers that read it check it matches the Basic
        credential — which keeps one request shape instead of two. ``Accept: application/json`` is
        for GitHub, whose endpoint answers form-encoded without it; every OIDC issuer answers JSON
        anyway.
        """
        data = {
            "client_id": self.client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        }
        auth: tuple[str, str] | None = None
        if self.provider.token_auth == "basic":
            auth = (self.client_id, self.client_secret)
        else:
            data["client_secret"] = self.client_secret
        if code_verifier:
            data["code_verifier"] = code_verifier
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    self.provider.token_url,
                    data=data,
                    auth=auth,
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                )
                if response.status_code != 200:  # noqa: PLR2004
                    # Redacted, not merely capped. Normally this body is an error JSON, but a
                    # misbehaving (or hostile) issuer can echo the request back — and that request
                    # carries the client_secret and the authorization code. Truncating to 500 chars
                    # still published both; a cap is not a redaction.
                    logger.error(
                        "Token exchange failed: HTTP %d — %s",
                        response.status_code,
                        _redacted(response.text, self.client_secret),
                    )
                    return None
                body = response.json()
                return body if isinstance(body, dict) else None
        except Exception:
            logger.exception("Token exchange error")
            return None

    async def prepare_link(self, claims: dict[str, Any]) -> User:
        """Validate the same provider policy as sign-in without creating an account or session."""
        user, _ = await self._prepare_user(claims)
        if not claim_is_true(user.metadata.get("verified_email")):
            raise SignInRefused("This provider did not verify the new identity's address.", status_code=403)
        return user

    async def _prepare_user(self, claims: dict[str, Any]) -> tuple[User, GroupRoles | None]:
        self.provider.admit(claims)
        user: User = await resolve_user(self.provider.create_user_from_data(claims))

        if self.groups_for is not None:
            user = user.model_copy(update={"groups": await self.groups_for(user)})

        # What this issuer's group mapping derives, decided before anything is written: a sign-in
        # the mapping refuses must leave no trace (ADR 0237).
        mapping = self.provider.group_roles
        derived = None
        if mapping is not None:
            derived = mapping.derive(user.groups, known=user.metadata.get(GROUPS_KNOWN_KEY, True) is not False)
            if not derived.known:
                if mapping.on_unknown == "refuse":
                    raise SignInRefused(
                        "Your groups could not be read from the identity provider, so this sign-in cannot "
                        "decide your access. Try again, or ask your administrator.",
                        status_code=403,
                    )
                logger.warning(
                    "A %s sign-in carried no complete group list; signing in with no group-derived roles",
                    self.provider.name,
                )

        # Tenant key decided once, here — never re-derived per-request from forwarded claims.
        tenant_key = self.provider.tenant_key_for(user)
        user = user.model_copy(update={"metadata": {**user.metadata, "tenant_key": tenant_key}})

        return user, derived

    async def authenticate_with_claims(self, claims: dict[str, Any]) -> AuthenticationResponse:
        """Resolve verified ID-token claims to an account and write the session they earn.

        The claims are the caller's to have verified — this method is reached only from a redirect
        provider that has already run :func:`~rb2.auth.id_token.verify_id_token` over them
        (ADR 0072). It was once ``authenticate_with_token``, which fetched userinfo itself; that
        endpoint is no longer read anywhere, by anyone, on any redirect path. A fallback to it would
        make verification optional in practice, which is the one thing the decision rules out.
        """
        try:
            user, derived = await self._prepare_user(claims)
            mapping = self.provider.group_roles

            # The account this sign-in resolves to may not be the one the factory proposed: an
            # identity linked earlier wins over the address (retired record 0069; current contract: ADR 0237).
            # Take the id back and stamp the session with it, or ownership and the session would name an
            # account that is not
            # the one the directory actually holds.
            resolved = await self.session_store.upsert_user(
                email=user.email,
                name=user.full_name or user.username,
                picture=user.metadata.get("picture"),
                hd=user.metadata.get("hd"),
                provider=self.provider.name,
                tenant_key=user.metadata.get("tenant_key"),
                email_verified=claim_is_true(user.metadata.get("verified_email")),
                subject=user.subject,
                # The issuer the verified token named, which pins the identity (ADR 0237). Absent on a
                # claims set that carries none — the launcher's hook before it forwarded one.
                issuer=str(claims["iss"]) if claims.get("iss") else None,
                group_roles=(derived.roles or ()) if derived is not None else None,
                group_roles_max_age=mapping.max_age if mapping is not None else None,
            )
            # Adopt both halves of the resolution into the snapshot the session will freeze:
            # the id (an identity linked earlier wins over the address) and the tenant (the
            # account's stored one — the tenant THIS provider derived is only used when the
            # account was created just now). The snapshot is what every later request's
            # Principal reads, so a provider-fresh tenant here would split one person's data
            # across two isolation boundaries.
            user = user.model_copy(
                update={
                    "user_id": resolved.user_id,
                    "metadata": {**user.metadata, "tenant_key": resolved.tenant_key},
                }
            )

            # Refused at the door, exactly as the local password backend refuses (`password.py`),
            # and this is the read that makes that module's "the two doors agree" claim true. A
            # disabled account was already 403ed on every later request by `_with_project_access`,
            # so this is not a bypass being closed — it is the session row that should never have
            # been written: rows an operator's switch-off leaves behind, which a later re-enable
            # would silently turn back into live logins.
            _, disabled = await self.session_store.get_user_access(resolved.user_id)
            if disabled:
                logger.info(
                    "Refused a %s sign-in for disabled account '%s' (%s)",
                    self.provider.name,
                    resolved.user_id,
                    mask_email(user.email),
                )
                return AuthenticationResponse(success=False, error_message="This account is disabled")

            # The upstream access token is deliberately NOT persisted — and is not even passed in
            # here any more. Groups were fetched above during this call, identity came from the
            # signed ID token, nothing reads a token back afterwards, and a plaintext ~1h credential
            # sitting in the DB for the 24h session lifetime is pure exposure that buys nothing.
            # Connection *grants* get Fernet-at-rest for the same "credential at rest" reason; the
            # base-login token just shouldn't be stored at all.
            session = new_session(user, provider=self.provider.name, expiry_hours=self.session_expiry_hours)
            await self.session_store.create_session(session)
            logger.info(
                "Account '%s' (%s) authenticated via %s",
                user.user_id,
                mask_email(user.email),
                self.provider.name,
            )
            return AuthenticationResponse(success=True, user=user, session_id=session.session_id)

        except SignInRefused as exc:
            # The application's own answer, not this server's: carried with its status so the route
            # (or the launcher's hook) tells the person what the app decided, not a generic failure.
            logger.info("Refused a %s sign-in: %s", self.provider.name, exc.detail)
            return AuthenticationResponse(success=False, error_message=exc.detail, status_code=exc.status_code)

        except AddressSuperseded as exc:
            # The address's previous holder verifiably moved away; whoever the issuer gave it to
            # next must not inherit the account (P1-4). An administrator has to decide.
            logger.warning("Refused a %s sign-in: %s", self.provider.name, exc)
            return AuthenticationResponse(success=False, error_message=str(exc))

        except AccountLinkRequired as exc:
            # Another account already uses this address and nothing authorized joining them (ADR
            # 0237). The person signs in as before and links this identity, or an operator does.
            logger.info("Refused a %s sign-in: %s", self.provider.name, exc)
            return AuthenticationResponse(success=False, error_message=str(exc), status_code=409)

        except UnverifiedIdentity as exc:
            # Not an error in this server: the issuer authenticated someone and would not vouch for
            # the address, so there is no account this sign-in may reach (retired record 0069; current
            # contract: ADR 0237). A refusal the person can act on — ask an administrator — rather than a 500
            # that reads like a bug.
            logger.warning("Refused a %s sign-in: %s", self.provider.name, exc)
            return AuthenticationResponse(success=False, error_message=str(exc))

        except Exception:
            logger.exception("OAuth2 authentication failed")
            return AuthenticationResponse(success=False, error_message="Authentication failed")

    async def validate_session(self, session_id: str) -> AuthenticationResponse:
        try:
            session = await self.session_store.get_session(session_id)
        except Exception:
            logger.exception("Session validation failed")
            return AuthenticationResponse(success=False, error_message="Session validation failed")
        if not session:
            return AuthenticationResponse(success=False, error_message="Invalid or expired session")
        return AuthenticationResponse(success=True, user=session.user)

    async def revoke_session(self, session_id: str) -> bool:
        try:
            return await self.session_store.delete_session(session_id)
        except Exception:
            logger.exception("Session revocation failed")
            return False


@dataclass
class AuthConfig:
    """The backend's static configuration, held on the auth extension's state for the app's lifetime.

    Deliberately holds no :class:`~rb2.db.Database` of its own: every request builds a
    short-lived ``OAuth2AuthenticationBackend`` (via :meth:`backend`) over the process-wide
    database the caller already owns — views are cheap and the Database is thread-safe, so
    there is no per-request resource to manage.
    """

    provider: OAuth2Provider
    client_id: str
    client_secret: str
    redirect_uri: str
    session_expiry_hours: int = 24
    #: The issuer's group directory, when it has one (``rb2.auth_google.google_groups``).
    groups_for: GroupResolver | None = None
    #: The project-local roles an operator may assign, ``ADMIN_ROLE`` first. Carried here rather
    #: than re-read from the environment per request so an explicitly-constructed config (a test,
    #: an app that builds its own) declares its vocabulary the same way a deployed one does.
    roles: tuple[str, ...] = (ADMIN_ROLE,)

    def sign_out_url(self, return_to: str) -> str | None:
        """Where to send the browser to end this provider's own session too, or ``None``."""
        return self.provider.sign_out_url(client_id=self.client_id, return_to=return_to)

    def backend(self, db: Database) -> OAuth2AuthenticationBackend:
        return OAuth2AuthenticationBackend(
            session_store=AuthSessionStore(db),
            provider=self.provider,
            client_id=self.client_id,
            client_secret=self.client_secret,
            redirect_uri=self.redirect_uri,
            session_expiry_hours=self.session_expiry_hours,
            groups_for=self.groups_for,
        )
