"""[ADR 0174] rb2-auth's half of the request-free identity seam: who a linked subject is, and what
this project will record as a link.

``LinkedIdentityDirectory`` reads ``auth/identities`` — the table a sign-in links through — and ends
in the same project-access rule both HTTP providers funnel through, so what is worth pinning is that
the disabled bit and the roles hold on this path, that a stale or unknown subject is ``Absent``, and
that ``link`` refuses everything but a live, same-tenant account whose own verified address the
provider asserts, with a reason a person can read.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from rb2.auth import auth
from rb2.auth.identity import LinkedIdentityDirectory
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import ADDRESSES, IDENTITIES, USERS
from rb2.core.identity import Absent, LinkRefused, Rejected, Resolved
from rb2.serve.app import build_fastapi_app

PROVIDER = "slack"


def _uid(label: str) -> str:
    return f"{label}-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def accounts(db_conn):
    """Accounts as a sign-in would create them, cleaned up by id afterwards (``auth/*`` is not
    tenant-scoped). Yields ``create(label, *, verified=True, roles=(), disabled=False)`` returning
    ``(user_id, email, tenant_key)``; every ``slack`` identity written during the test is swept too."""
    created: list[tuple[str, str]] = []
    store = AuthSessionStore(db_conn)

    async def create(label: str, *, verified: bool = True, roles: list[str] | None = None, disabled: bool = False):
        email = f"{_uid(label)}@example.com"
        resolved = await store.upsert_user(email=email, name=label, email_verified=verified)
        created.append((resolved.user_id, email))
        if roles or disabled:
            await store.update_user_access(resolved.user_id, roles=list(roles or []), disabled=disabled)
        return resolved.user_id, email, resolved.tenant_key

    yield create

    with db_conn.write_sync("auth") as txn:
        ids = {user_id for user_id, _ in created}
        for key, row in txn.prefix(IDENTITIES, PROVIDER):
            if row.get("user_id") in ids or key[1].startswith("T-test:"):
                txn.delete(IDENTITIES, key)
        for user_id, email in created:
            if txn.get(USERS, (user_id,)) is not None:
                txn.delete(USERS, (user_id,))
            txn.delete(ADDRESSES, (email,))


def _subject() -> str:
    return f"T-test:{uuid.uuid4().hex[:6]}"


async def test_a_linked_subject_resolves_to_its_account_with_tenant_and_roles(db_conn, accounts):
    user_id, email, tenant = await accounts("alice", roles=["slack", "reviewer"])
    directory = LinkedIdentityDirectory(db_conn)
    subject = _subject()

    await directory.link(
        user_id=user_id, tenant_key=tenant, provider=PROVIDER, subject=subject, email=email, email_verified=True
    )
    outcome = await directory.principal_for(PROVIDER, subject)

    assert isinstance(outcome, Resolved)
    principal = outcome.principal
    assert principal.user_id == user_id
    assert principal.tenant_key == tenant
    assert (principal.email, principal.email_verified) == (email, True)
    # The project's own record, and nothing else: roles land on `roles` and copy into `groups`
    # (ADR 0073); there is no identity provider here to contribute a group of its own.
    assert principal.roles == ["reviewer", "slack"]
    assert principal.groups == ["reviewer", "slack"]
    assert not principal.anonymous


async def test_an_unknown_subject_is_absent_and_a_disabled_account_is_rejected(db_conn, accounts):
    directory = LinkedIdentityDirectory(db_conn)
    assert await directory.principal_for(PROVIDER, _subject()) == Absent()

    user_id, email, tenant = await accounts("mallory")
    subject = _subject()
    await directory.link(
        user_id=user_id, tenant_key=tenant, provider=PROVIDER, subject=subject, email=email, email_verified=True
    )
    await AuthSessionStore(db_conn).update_user_access(user_id, roles=[], disabled=True)

    outcome = await directory.principal_for(PROVIDER, subject)
    assert isinstance(outcome, Rejected)
    assert outcome.status_code == 403
    assert "disabled" in outcome.detail


async def test_link_is_idempotent_and_unlink_forgets_every_subject_of_the_provider(db_conn, accounts):
    user_id, email, tenant = await accounts("bob")
    directory = LinkedIdentityDirectory(db_conn)
    first, second = _subject(), _subject()
    for subject in (first, first, second):  # the repeated link is a no-op, not a refusal
        await directory.link(
            user_id=user_id, tenant_key=tenant, provider=PROVIDER, subject=subject, email=email, email_verified=True
        )
    assert isinstance(await directory.principal_for(PROVIDER, first), Resolved)
    assert isinstance(await directory.principal_for(PROVIDER, second), Resolved)

    assert await directory.unlink(user_id=user_id, provider=PROVIDER) == 2
    assert await directory.principal_for(PROVIDER, first) == Absent()
    assert await directory.principal_for(PROVIDER, second) == Absent()
    assert await directory.unlink(user_id=user_id, provider=PROVIDER) == 0


async def test_link_refuses_an_address_that_is_not_the_accounts_own(db_conn, accounts):
    user_id, email, tenant = await accounts("carol")
    _, someone_elses, _ = await accounts("dave")
    directory = LinkedIdentityDirectory(db_conn)

    with pytest.raises(LinkRefused, match="not one of the addresses on your account"):
        await directory.link(
            user_id=user_id,
            tenant_key=tenant,
            provider=PROVIDER,
            subject=_subject(),
            email=someone_elses,
            email_verified=True,
        )
    with pytest.raises(LinkRefused, match="not one of the addresses"):
        await directory.link(
            user_id=user_id,
            tenant_key=tenant,
            provider=PROVIDER,
            subject=_subject(),
            email="nobody@example.com",
            email_verified=True,
        )
    # The provider must vouch for the address — the account's own, unverified, is still refused.
    with pytest.raises(LinkRefused, match="did not vouch for a verified e-mail"):
        await directory.link(
            user_id=user_id, tenant_key=tenant, provider=PROVIDER, subject=_subject(), email=email, email_verified=False
        )
    with pytest.raises(LinkRefused, match="did not vouch"):
        await directory.link(
            user_id=user_id, tenant_key=tenant, provider=PROVIDER, subject=_subject(), email=None, email_verified=True
        )
    # Case and whitespace are not a different address.
    await directory.link(
        user_id=user_id,
        tenant_key=tenant,
        provider=PROVIDER,
        subject=_subject(),
        email=f"  {email.upper()} ",
        email_verified=True,
    )


async def test_link_refuses_a_subject_that_proves_someone_else(db_conn, accounts):
    alice, alice_email, tenant = await accounts("alice")
    bob, bob_email, bob_tenant = await accounts("bob")  # a personal account is a tenant of one (ADR 0045)
    directory = LinkedIdentityDirectory(db_conn)
    subject = _subject()
    await directory.link(
        user_id=alice, tenant_key=tenant, provider=PROVIDER, subject=subject, email=alice_email, email_verified=True
    )

    with pytest.raises(LinkRefused, match="already linked to a different user"):
        await directory.link(
            user_id=bob, tenant_key=bob_tenant, provider=PROVIDER, subject=subject, email=bob_email, email_verified=True
        )
    # Refused, never moved: the subject still proves Alice.
    outcome = await directory.principal_for(PROVIDER, subject)
    assert isinstance(outcome, Resolved) and outcome.principal.user_id == alice


async def test_link_refuses_a_missing_pending_disabled_or_foreign_tenant_account(db_conn, accounts):
    directory = LinkedIdentityDirectory(db_conn)
    store = AuthSessionStore(db_conn)

    with pytest.raises(LinkRefused, match="Sign in to this project first"):
        await directory.link(
            user_id="acct_nobody",
            tenant_key="t",
            provider=PROVIDER,
            subject=_subject(),
            email="x@example.com",
            email_verified=True,
        )

    pending_email = f"{_uid('pending')}@example.com"
    await store.create_pending_user(email=pending_email, name="Pending", roles=[])
    pending_id = await db_conn.aread(lambda v: AuthSessionStore._account_for_address_in(v, pending_email))
    try:
        with pytest.raises(LinkRefused, match="Sign in to this project first"):
            await directory.link(
                user_id=pending_id,
                tenant_key="t",
                provider=PROVIDER,
                subject=_subject(),
                email=pending_email,
                email_verified=True,
            )
    finally:
        with db_conn.write_sync("auth") as txn:
            txn.delete(USERS, (pending_id,))
            txn.delete(ADDRESSES, (pending_email,))

    user_id, email, tenant = await accounts("erin", disabled=True)
    with pytest.raises(LinkRefused, match="deactivated"):
        await directory.link(
            user_id=user_id, tenant_key=tenant, provider=PROVIDER, subject=_subject(), email=email, email_verified=True
        )

    user_id, email, tenant = await accounts("frank")
    with pytest.raises(LinkRefused, match="different organisation"):
        await directory.link(
            user_id=user_id,
            tenant_key=f"not-{tenant}",
            provider=PROVIDER,
            subject=_subject(),
            email=email,
            email_verified=True,
        )
    assert await directory.principal_for(PROVIDER, _subject()) == Absent()


async def test_the_auth_extension_contributes_the_directory_to_the_runtime(db_conn, accounts, monkeypatch):
    """End to end: with rb2-auth installed, a channel asking the runtime gets this directory's answer."""
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    user_id, email, tenant = await accounts("grace", roles=["slack"])
    subject = _subject()
    await LinkedIdentityDirectory(db_conn).link(
        user_id=user_id, tenant_key=tenant, provider=PROVIDER, subject=subject, email=email, email_verified=True
    )

    app = build_fastapi_app(adapters={}, extensions={"auth": auth()}, db=db_conn)
    with TestClient(app):
        runtime = app.state.runtime
        outcome = await runtime.principal_for_identity(PROVIDER, subject)
        assert isinstance(outcome, Resolved)
        assert (outcome.principal.user_id, outcome.principal.roles) == (user_id, ["slack"])
        assert await runtime.principal_for_identity(PROVIDER, _subject()) == Absent()
        await runtime.unlink_identity(user_id=user_id, provider=PROVIDER)
        assert await runtime.principal_for_identity(PROVIDER, subject) == Absent()
