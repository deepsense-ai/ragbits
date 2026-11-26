"""The launcher's login hook, hosted here (ADR 0144, ADR 0151, ADR 0154).

The Rust launcher owns browser sign-in. It verifies the person itself and then asks the
project — ``POST /api/launcher/auth/login``, signed for the ``authentication-hook`` scope — to map
them to an application account and session. This module answers that call with the same machinery
the redirect flow uses: the declared provider's ``user_factory`` builds the user, the store resolves
the account, a session lands in ``auth/*``. The application's part is three things it already
owns: the factory it handed its provider, a ``console_role`` rule and an ``on_login`` callback for
the provider tokens it wants to keep.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr
from rb2.db import Database
from rb2.ext import Principal
from rb2.ext.config import default_tenant
from rb2.ext.http import database, launcher_only
from rb2.ext.identity import Rejected, Resolved, apply_account_authority

from .backends import new_session
from .developer import DeveloperRecord, DeveloperSignInProvider
from .registry import (
    ClaimsSignInProvider,
    PasswordSignInProvider,
    SignInCompleted,
    SignInFailed,
    SignInUnavailableError,
    registry_of,
)
from .session_store import (
    AccountLinkRequired,
    AddressSuperseded,
    AuthSessionStore,
    IdentityLinkRefused,
    UnverifiedIdentity,
    session_store,
    user_model_of,
)
from .types import SignInRefused, User

logger = logging.getLogger(__name__)

#: The route the launcher calls after it verified a sign-in (ADR 0144).
HOOK_PATH = "/api/launcher/auth/login"
#: The launcher-token scope that call carries; nothing else is admitted.
HOOK_SCOPE = "authentication-hook"
#: Where the launcher tells the project which providers it offers: a JSON list of
#: ``{"name", "display_name"}``, set in the project's environment at start (ADR 0144).
PROVIDERS_ENV = "RAGBITS_AUTH_PROVIDERS"


class VerifiedLogin(BaseModel):
    """The hook's input: a person the launcher has already verified with the named provider."""

    version: int = Field(ge=1, le=1)
    provider: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    #: The same verified token's raw `sub`, when the launcher's `subject_claim` selected another id.
    #: Separate from forwarded claims: only the launcher can authorize this migration.
    previous_subject: str | None = Field(default=None, min_length=1)
    email: str = Field(min_length=1)
    email_verified: bool
    access_token: SecretStr | None = None
    refresh_token: SecretStr | None = None
    expires_in: int | None = Field(default=None, ge=0)
    #: What the launcher's developer page described (ADR 0167); only a developer sign-in has one.
    developer: DeveloperRecord | None = None
    #: The ``iss`` of the ID token the launcher verified, which pins the identity to its issuer
    #: (ADR 0237). Optional, so a launcher that does not send it is answered exactly as before.
    issuer: str | None = Field(default=None, max_length=2048)
    #: Further claims of that verified token the launcher's provider is configured to forward
    #: (``forward_claims``) — an Entra tenant id, object id, groups or app roles, say. Read by the
    #: provider's ``user_factory``; they never override ``sub``, ``email`` or ``email_verified``.
    forwarded_claims: dict[str, Any] | None = None

    def claims(self) -> dict[str, Any]:
        """This login as the claims a provider's ``user_factory`` reads.

        The same names an ID token carries (``sub``, ``email``, ``email_verified``), so one factory
        serves the redirect flow and the launcher alike; ``provider`` names which issuer said so.
        The tokens are not claims and stay out: they go to ``on_login`` with the session. A
        developer record rides under ``developer``, for :class:`~rb2.auth.developer.DeveloperSignInProvider`.
        """
        claims: dict[str, Any] = {
            # Forwarded claims first, so the launcher's own verdict on who this is always wins.
            **(self.forwarded_claims or {}),
            "sub": self.subject,
            "email": self.email,
            "email_verified": self.email_verified,
            "provider": self.provider,
        }
        if self.issuer:
            claims["iss"] = self.issuer
        else:
            claims.pop("iss", None)
        # Only the typed field may carry a developer record: a forwarded claim of that name is dropped.
        claims.pop("developer", None)
        if self.developer is not None:
            claims["developer"] = self.developer.model_dump()
        return claims


class VerifiedLink(VerifiedLogin):
    session_id: str = Field(min_length=1)


@runtime_checkable
class LinkProvider(Protocol):
    async def prepare_link(self, db: Database, claims: dict[str, Any]) -> User: ...


@dataclass(frozen=True)
class LauncherLogin:
    """What ``on_login`` receives once the session exists: the user, its session and the launcher's login
    with the provider tokens, for an application that keeps integration credentials of its own."""

    user: User
    session_id: str
    login: VerifiedLogin


#: The console role to provision this person with, from the application's own rule (ADR 0151,
#: narrowed by ADR 0222): read only while the launcher has recorded no decision for the account, and
#: never again after. ``None`` means no opinion yet; ``""`` means decided, no role.
ConsoleRole = Callable[[User], "str | None"]
#: The id this application's own requests name this person by, where that is not the auth store's —
#: what the launcher links its account to (ADR 0222). ``None`` means the user's ``user_id``.
AccountId = Callable[[User], str]
#: Called after the session is written, with the login's tokens. An exception here refuses the sign-in
#: and takes the session back; a :class:`~rb2.auth.types.SignInRefused` keeps its status.
OnLogin = Callable[[LauncherLogin], Awaitable[None]]


def launcher_sign_in_providers() -> list[dict[str, str]]:
    """The providers the launcher offers, from its environment; empty until it supplies them."""
    raw = os.environ.get(PROVIDERS_ENV)
    if raw is None:
        return []
    try:
        declared = json.loads(raw)
    except ValueError:
        logger.warning("%s is not JSON; the sign-in description names no provider", PROVIDERS_ENV)
        return []
    providers: list[dict[str, str]] = []
    for entry in declared if isinstance(declared, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            providers.append(
                {
                    "name": entry["name"],
                    "display_name": str(entry.get("display_name") or entry["name"]),
                    "kind": str(entry.get("kind") or "oidc"),
                }
            )
    return providers


def launcher_sign_in_description(providers: list[dict[str, str]], *, roles: list[str]) -> dict[str, Any]:
    """The launcher's providers, including its own password form, under its authority.

    The sign-in methods page (ADR 0235) is offered only when there is something to link there: a
    provider that verifies who signed in (an OIDC issuer, or GitHub, ADR 0276), and another way this
    person could have signed in. A single provider leaves nothing.
    """
    redirects = [provider for provider in providers if provider.get("kind") != "credentials"]
    credentials = [provider for provider in providers if provider.get("kind") == "credentials"]
    linkable = any(provider.get("kind") in {"oidc", "github"} for provider in providers) and len(providers) > 1
    return {
        "enabled": True,
        "authority": "launcher",
        **({"account_links_url": "/admin/sign-ins"} if linkable else {}),
        "auth_types": [*(["oauth2"] if redirects else []), *(["password"] if credentials else [])],
        "oauth2_providers": [provider["name"] for provider in redirects],
        # Every launcher provider is a button that starts at the launcher, whatever it is there.
        "providers": [
            {**provider, "kind": "credentials" if provider in credentials else "redirect"} for provider in providers
        ],
        "roles": roles,
    }


def launcher_login_router(
    *,
    console_role: ConsoleRole | None,
    on_login: OnLogin | None,
    admit_launcher_identity: bool = False,
    account_id: AccountId | None = None,
) -> APIRouter:
    """The hook's route. Inert without a launcher: the signature check refuses every call."""
    hook = APIRouter()

    @hook.post("/api/launcher/auth/link", dependencies=[Depends(launcher_only(HOOK_SCOPE))])
    async def link(request: Request, identity: VerifiedLink) -> dict:
        if not identity.email_verified or identity.developer is not None:
            raise HTTPException(status_code=403, detail="A verified sign-in provider is required")
        provider = registry_of(request).by_name(identity.provider)
        store = session_store(request)
        session = await store.get_session(identity.session_id)
        if session is None:
            raise HTTPException(status_code=401, detail="Sign in again before linking an account")
        principal = Principal(
            user_id=account_id(session.user) if account_id else session.user.user_id,
            tenant_key=session.user.metadata.get("tenant_key") or "",
        )
        access = await apply_account_authority(
            getattr(request.app.state, "scope_source", None),
            Resolved(principal),
            database(request),
        )
        if isinstance(access, Rejected):
            raise HTTPException(status_code=access.status_code, detail=access.detail)
        try:
            if isinstance(provider, LinkProvider):
                user = await provider.prepare_link(database(request), identity.claims())
            elif provider is None and admit_launcher_identity:
                user = user_model_of(request)(
                    user_id=session.user.user_id,
                    subject=identity.subject,
                    username=identity.email,
                    email=identity.email,
                )
            else:
                raise HTTPException(status_code=403, detail="This application does not admit linking that provider")
            # Custom applications can use a provider-specific data key (for example google_<sub>).
            # A link must never make the same auth account reach a different application's account.
            user = user.model_copy(update={"user_id": session.user.user_id})
            if account_id is not None and account_id(user) != account_id(session.user):
                raise HTTPException(status_code=409, detail="This provider would change the application account")
            return await store.link_from_session(
                identity.session_id,
                provider=identity.provider,
                # The subject the provider's factory derived (Entra's `oid`, say), which is the one
                # sign-in looks the identity up by — not the raw subject the launcher forwarded.
                subject=user.subject or identity.subject,
                issuer=identity.issuer,
                email=identity.email,
            )
        except SignInRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except IdentityLinkRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @hook.post(HOOK_PATH, dependencies=[Depends(launcher_only(HOOK_SCOPE))])
    async def login(request: Request, identity: VerifiedLogin) -> dict[str, str]:
        # A launcher-verified address is required even when it used its own password form:
        # an address nobody vouched for reaches no application account (retired record 0069; current contract:
        # ADR 0237).
        if not identity.email_verified:
            raise HTTPException(status_code=403, detail="This application admits verified addresses only")
        provider = registry_of(request).by_name(identity.provider)
        default_identity = (provider is None and admit_launcher_identity) or isinstance(
            provider, PasswordSignInProvider
        )
        if not isinstance(provider, ClaimsSignInProvider) and not default_identity:
            # Undeclared is unadmitted: the application said which issuers it takes by listing them.
            # A developer sign-in (ADR 0167) to an application that did not declare one ends here.
            raise HTTPException(status_code=403, detail="This application does not admit that provider")
        if identity.developer is not None and not isinstance(provider, DeveloperSignInProvider):
            # A description of a person is only ever believed by the provider that exists to take one.
            raise HTTPException(status_code=403, detail="Only the developer sign-in takes a developer record")
        try:
            if identity.previous_subject is not None:
                try:
                    await session_store(request).rekey_identity(
                        provider=identity.provider,
                        previous_subject=identity.previous_subject,
                        subject=identity.subject,
                        issuer=identity.issuer,
                    )
                except IdentityLinkRefused as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
            if default_identity:
                store = session_store(request)
                try:
                    account = await store.upsert_user(
                        email=identity.email,
                        name=identity.email,
                        provider=identity.provider,
                        subject=identity.subject,
                        email_verified=True,
                        tenant_key=default_tenant(),
                        issuer=identity.issuer,
                    )
                except AccountLinkRequired as exc:
                    # Another account already uses this address and nothing authorized the join
                    # (ADR 0237): a refusal the person can act on, not a 500.
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except (AddressSuperseded, UnverifiedIdentity) as exc:
                    raise HTTPException(status_code=403, detail=str(exc)) from exc
                _, disabled = await store.get_user_access(account.user_id)
                if disabled:
                    raise HTTPException(status_code=403, detail="User access is disabled")
                user = user_model_of(request)(
                    user_id=account.user_id,
                    username=identity.email,
                    email=identity.email,
                    full_name=identity.email,
                    metadata={"tenant_key": account.tenant_key, "verified_email": True},
                )
                session = new_session(user, provider=identity.provider, expiry_hours=24)
                await store.create_session(session)
                outcome = SignInCompleted(user=user, session_id=session.session_id)
            else:
                outcome = await provider.sign_in_with_claims(database(request), identity.claims())
        except SignInUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        match outcome:
            case SignInCompleted(user=user, session_id=session_id):
                pass
            case SignInFailed(reason="refused", status_code=status_code, message=message):
                raise HTTPException(status_code=status_code or 403, detail=message or "Sign-in refused")
            case SignInFailed(message=message):
                raise HTTPException(status_code=403, detail=message or "Sign-in refused")
            case other:
                logger.error(
                    "Sign-in provider '%s' returned %r from sign_in_with_claims()", identity.provider, type(other)
                )
                raise HTTPException(status_code=500, detail="Sign-in provider misbehaved")
        # `email` is the launcher's own, verbatim: it compares the two and refuses a mismatch.
        profile: dict[str, str] = {
            "user_id": user.user_id,
            "session_id": session_id,
            "email": identity.email,
            "full_name": user.full_name or user.username,
            "account_id": account_id(user) if account_id is not None else user.user_id,
        }
        try:
            await session_store(request).bind_application_account(user.user_id, profile["account_id"])
            if isinstance(provider, DeveloperSignInProvider):
                await provider.apply_record(request, user, identity.claims())
            if console_role is not None:
                role = console_role(user)
                if role is not None:
                    profile["console_role"] = role
            if on_login is not None:
                await on_login(LauncherLogin(user=user, session_id=session_id, login=identity))
        except IdentityLinkRefused as exc:
            await take_back(request, session_id)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SignInRefused as exc:
            await take_back(request, session_id)
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except Exception:
            await take_back(request, session_id)
            raise
        logger.info("Account '%s' signed in through the launcher via %s", user.user_id, identity.provider)
        return profile

    async def take_back(request: Request, session_id: str) -> None:
        # The application's part failed after the session was written. A sign-in is all or nothing:
        # the launcher hears a failure, so no row may linger in `auth/sessions` for a session nobody
        # was told about.
        await AuthSessionStore(database(request)).delete_session(session_id)
        logger.warning("Took back session '%s': the application's login callback failed", session_id)

    return hook
