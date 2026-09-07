"""The local `password` provider: signing in with a username and a password this project stores.

The whole reason this exists is a deployment with no IdP behind it — a demo, an air-gapped install,
a project on its first day — where the OAuth2 flow has nowhere to redirect to and the admin console
can only ever report that nobody has signed in (ADR 0047).

What it deliberately is *not* is a second kind of session. A local login ends at the same
:func:`~rb2.auth.backends.new_session` the OAuth2 callback uses, writes the same ``auth/sessions``
row, and is read back by the same :class:`~rb2.auth.identity.SessionCookieProvider`. Everything
downstream — the cookie, the expiry, ``get_principal``, the project's ``roles``/``disabled`` — is
already provider-agnostic, so the only genuinely new thing here is *verifying* the credential.

Sign-in refuses in three distinguishable ways, and keeping them apart is a decision rather than an
accident of the code:

- **credentials** — wrong password, no such account, or a username that is not even well-formed.
  One outcome for all three, because telling them apart is an oracle for which local usernames
  exist. The timing is levelled to match (:func:`~rb2.auth.credentials.spend_absent_user_work`).
- **disabled** — the right password for an account an administrator switched off. Reported apart
  from a bad password on purpose: the caller already proved they hold the credential, so nothing is
  disclosed, and a client that cannot tell the two apart will retry the login forever. It mirrors
  what :func:`~rb2.auth.identity._with_project_access` answers on every later request.
- **throttled** — the window is spent. Answered *before* any hashing, so the rate limit also bounds
  the argon2 work an unauthenticated caller can make this process do.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from .backends import new_session
from .credentials import (
    PASSWORD_PROVIDER,
    InvalidCredentialError,
    mask_email,
    spend_absent_user_work,
    validate_username,
    verify_password,
)
from .session_store import AuthSessionStore
from .throttle import LoginThrottles
from .types import User

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LoginAccepted:
    user: User
    session_id: str
    must_change_password: bool


@dataclass(frozen=True, slots=True)
class LoginRefused:
    reason: Literal["credentials", "disabled", "throttled"]


LoginOutcome = LoginAccepted | LoginRefused


class PasswordAuthenticationBackend:
    """Verifies a local credential and issues a session for it.

    Holds the throttle by reference rather than owning one: the counters have to outlive the
    request, and a backend built per-request (as the OAuth2 one is) would otherwise start every
    login with an empty window — a rate limit that never limits anything.
    """

    def __init__(
        self,
        session_store: AuthSessionStore,
        throttles: LoginThrottles,
        session_expiry_hours: int = 24,
    ) -> None:
        self.session_store = session_store
        self.throttles = throttles
        self.session_expiry_hours = session_expiry_hours

    async def authenticate(self, username: str, password: str, *, address: str | None) -> LoginOutcome:
        try:
            normalized = validate_username(username)
        except InvalidCredentialError:
            # Cannot name an existing account, so there is nothing to verify — but it still counts
            # against the address, or a malformed-username flood would be free.
            self.throttles.record_failure(username=_unusable_username(username), address=address)
            return LoginRefused("credentials")

        if self.throttles.blocked(username=normalized, address=address):
            # Masked: this line lands in the agent's log, which the console serves to any
            # authenticated role (`GET /ragbits/api/agents/{name}/logs` carries no role layer), so a
            # full address here would make that log an enumerable user directory. The domain is
            # kept because it is what makes a throttle line useful.
            logger.warning("Local login throttled for %s", mask_email(normalized))
            return LoginRefused("throttled")

        # The address names the account; it is no longer the account's id (ADR 0071). One point
        # read, and the same read a redirect sign-in makes — which is what keeps "a password on
        # Monday, Google on Tuesday" one account.
        user_id = await self.session_store.account_for_address(normalized)
        credential = await self.session_store.get_credential(user_id) if user_id else None
        if credential is None:
            await spend_absent_user_work(password)
            self.throttles.record_failure(username=normalized, address=address)
            return LoginRefused("credentials")

        matched, rehashed = await verify_password(credential.password_hash, password)
        if not matched:
            self.throttles.record_failure(username=normalized, address=address)
            return LoginRefused("credentials")

        roles, disabled = await self.session_store.get_user_access(user_id)
        if disabled:
            # Refused at the door, not only at `get_principal`. Without this a switched-off user
            # still mints a valid session row on every attempt — rows that outlive nothing useful
            # and that a later re-enable would silently turn back into live logins.
            logger.info("Local login refused for disabled account '%s' (%s)", user_id, mask_email(normalized))
            return LoginRefused("disabled")

        self.throttles.record_success(username=normalized, address=address)
        tenant_key = await self.session_store.account_tenant(user_id) or user_id
        if rehashed is not None:
            # The argon2 parameters moved since this secret was stored. Nothing the user knows
            # changed, so this must not disturb `must_change_password`.
            await self.session_store.upgrade_password_hash(user_id, password_hash=rehashed)

        user = User(
            user_id=user_id,
            username=credential.username,
            email=None,
            full_name=None,
            # Left empty on the session snapshot exactly as the OAuth2 path leaves it: project
            # roles are read fresh on every request by `_with_project_access`, so baking them in
            # here would only create a stale second copy that a role change never reaches.
            groups=[],
            metadata={
                "provider": PASSWORD_PROVIDER,
                # The ACCOUNT's stored tenant, not one derived here: this row may have been
                # created by a Google sign-in whose tenant is the Workspace domain, and a
                # password session stamping `user_id` instead would put the same person's data
                # behind a different isolation boundary (P0-1 of the linking review). The
                # fallback covers a row provisioned before tenants were stamped.
                "tenant_key": tenant_key,
            },
        )
        session = new_session(user, provider=PASSWORD_PROVIDER, expiry_hours=self.session_expiry_hours)
        await self.session_store.create_session(session)
        # The account id correlates this across a rename; the masked address says which domain and
        # roughly who, at the time of the event, without putting PII in a viewer-readable file.
        logger.info(
            "Account '%s' (%s) authenticated via %s (roles=%d)",
            user_id,
            mask_email(normalized),
            PASSWORD_PROVIDER,
            len(roles),
        )
        return LoginAccepted(
            user=user,
            session_id=session.session_id,
            must_change_password=credential.must_change_password,
        )


def _unusable_username(raw: str) -> str:
    """A throttle key for a username too malformed to normalize.

    Truncated, so an attacker cannot grow the counter map a megabyte at a time by sending enormous
    usernames — the map is keyed by whatever arrives here.
    """
    return raw.strip().lower()[:64]
