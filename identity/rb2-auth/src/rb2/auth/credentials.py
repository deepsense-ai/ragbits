"""The `password` provider's credential: what a local username is, and how its secret is stored.

Hashing is **argon2id**, via ``argon2-cffi`` (ADR 0047). It was picked over ``pwdlib`` because it
is the smaller dependency for what is needed here — one algorithm, no scheme registry to
configure — and because ``argon2-cffi``'s ``check_needs_rehash`` gives the parameter-upgrade path
for free: raising the cost factors later re-hashes each user's secret on their next successful
login, with no migration and no reset. Library defaults (RFC 9106's second recommended profile:
t=3, m=64 MiB, p=4) are deliberately not pinned here — the point of taking that dependency is that
it moves its floor up over time, and the stored hash string carries the parameters it was made with,
so an old hash keeps verifying.

The one rule this module exists to enforce: **hashing never runs on the event loop.** Argon2 is
memory-hard on purpose — tens of milliseconds and 64 MiB per call is the feature — so a bare
``ph.hash(...)`` inside ``async def`` stalls every other request on the worker for the duration.
Both entry points here are ``async`` and both hand the work to a thread.
"""

from __future__ import annotations

import asyncio
import re
import secrets
from dataclasses import dataclass
from datetime import datetime

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

#: The provider name a local account carries — on its ``auth/users`` row, on the :class:`Session`
#: it signs in with, and in the ``auth_types`` the sign-in description advertises. One constant, so
#: the stored row and the wire contract cannot drift apart.
PASSWORD_PROVIDER = "password"

#: A local username, lowercased. Letters/digits/dot/hyphen, starting with a letter.
#:
#: The underscore is banned, and that is load-bearing rather than taste: the local ``user_id`` *is*
#: the normalized username (see :func:`user_id_for`), and the OAuth2 side mints ``google_<sub>``
#: (``providers._google_user_factory``). With ``_`` unavailable no local username can ever be
#: spelled to land on an OAuth2 user's row — the two id spaces cannot overlap, so a local account
#: can never be created *onto* a Google identity, whatever an administrator types.
#:
#: The character set is also a subset of what the launcher's admin relay accepts in a path segment
#: (``crates/ragbits/src/admin.rs`` — alphanumeric plus ``_-.``), so every local user id this package
#: can produce is addressable through it. A ``:``-separated scheme would not have been.
USERNAME_PATTERN = re.compile(r"^[a-z][a-z0-9.-]{2,63}$")

#: Floor on a password's length. Above NIST SP 800-63B's 8, because a local account here has no
#: second factor, no email-based recovery, and — throttling being per-instance (ADR 0025) —
#: a rate limit an attacker can widen by spreading attempts across a project's instances.
MIN_PASSWORD_LENGTH = 12

#: Ceiling, so a login request cannot ask for unbounded hashing work. Argon2's cost is set by its
#: parameters rather than the input length, but the input is still copied and fed through a hash,
#: and there is no legitimate 100 KiB passphrase.
MAX_PASSWORD_LENGTH = 1024

_hasher = PasswordHasher()

#: A real hash of a value nobody knows, verified against whenever the named user does not exist, so
#: that "no such user" and "wrong password" cost the same wall-clock. Built once, lazily: at import
#: it would add an argon2 round to every process start, including the many that never see a login.
_absent_user_hash: str | None = None


class InvalidCredentialError(ValueError):
    """A username or password that is malformed — rejected before it reaches storage."""


@dataclass(frozen=True, slots=True)
class Credential:
    """One local account's stored secret, as read back from ``auth/credentials``.

    Frozen, and deliberately a type rather than the raw row dict: this is the one value in the
    package that must never be serialized to a caller, and a named type makes that reviewable —
    a ``dict`` merges into a response body by accident, this does not.
    """

    user_id: str
    username: str
    password_hash: str
    must_change_password: bool
    updated_at: datetime


def normalize_username(raw: str) -> str:
    """The canonical form of a typed username: surrounding space dropped, lowercased.

    Applied on *every* path that names a user — login, set, change — so that ``Alice``, ``alice``
    and `` alice `` are one account rather than three, and so a login can never miss a credential
    that a differently-cased set-password call wrote.
    """
    return raw.strip().lower()


def validate_username(raw: str) -> str:
    """Normalize and check a username, or raise :class:`InvalidCredentialError`."""
    username = normalize_username(raw)
    if not USERNAME_PATTERN.match(username):
        raise InvalidCredentialError(
            "Username must be 3-64 characters of lowercase letters, digits, '.' or '-', and start with a letter"
        )
    return username


def validate_password(password: str) -> str:
    """Check a proposed password's length, or raise :class:`InvalidCredentialError`.

    Length only. Composition rules ("one digit, one symbol") are not checked on purpose: NIST
    SP 800-63B advises against them, they push users toward predictable substitutions, and the
    thing that actually protects a local account here is the argon2id cost plus the throttle.
    """
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise InvalidCredentialError(
            f"Password must be between {MIN_PASSWORD_LENGTH} and {MAX_PASSWORD_LENGTH} characters"
        )
    return password


def user_id_for(username: str) -> str:
    """The ``auth/users`` id a local username owns.

    Derived rather than allocated, which is what lets login resolve a credential in one point read
    with no ``username -> user_id`` index to keep consistent. The cost is that renaming a local user
    is a new identity, not an update — acceptable for a provider whose whole point is a deployment
    with no directory behind it, and recorded here so nobody mistakes it for an oversight.
    """
    return normalize_username(username)


async def hash_password(password: str) -> str:
    """An argon2id hash of ``password``, computed off the event loop."""
    return await asyncio.to_thread(_hasher.hash, password)


async def verify_password(password_hash: str, password: str) -> tuple[bool, str | None]:
    """``(matched, rehashed)`` — computed off the event loop.

    ``rehashed`` is a fresh hash under the current parameters when the stored one was made with
    weaker ones, else ``None``. The caller writes it back on success; ignoring it is safe, it just
    means the upgrade waits for the next login.
    """
    return await asyncio.to_thread(_verify_sync, password_hash, password)


async def spend_absent_user_work(password: str) -> None:
    """Do the work a real verification would have, and discard it.

    Called when the named user has no credential row. Without it the two answers are trivially
    distinguishable by timing — a miss returns in microseconds, a hit in tens of milliseconds — and
    the login route becomes an oracle for which local usernames exist. The uniform 401 body is only
    half of that defence; this is the other half.
    """
    global _absent_user_hash
    if _absent_user_hash is None:
        _absent_user_hash = await hash_password(secrets.token_urlsafe(32))
    await verify_password(_absent_user_hash, password)


def _verify_sync(password_hash: str, password: str) -> tuple[bool, str | None]:
    try:
        _hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return (False, None)
    except (VerificationError, InvalidHashError):
        # A stored hash this build cannot parse — a truncated row, or one written by a scheme that
        # is no longer installed. It is not a match, and it is not the caller's fault, so it is
        # logged by the caller as a failed login rather than raised into a 500.
        return (False, None)
    if _hasher.check_needs_rehash(password_hash):
        return (True, _hasher.hash(password))
    return (True, None)
