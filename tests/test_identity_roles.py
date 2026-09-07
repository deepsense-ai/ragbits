"""[ADR 0073] A role is administrator-assigned and separate from a group.

The point of separating the two fields is that exactly one of them may be trusted for a decision,
so these tests are mostly about *provenance*: what can and cannot put a name into
``Principal.roles``. The gate that will read it does not exist yet — this is the field it will read,
and the invariant it will depend on.

``groups`` must keep behaving exactly as it did, roles included, because that is where every agent
written so far reads them.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from ag_ui.core import RunAgentInput
from ag_ui.core import UserMessage as AguiUserMessage
from rb2.auth.identity import _with_project_access
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import ADDRESSES, USERS
from rb2.core.adapter import TurnContext
from rb2.core.principal import Principal
from rb2.core.registration import user_context_from


@pytest.fixture
def directory(db_conn):
    """The project's own access directory — the only thing allowed to write a role.

    Yields ``assign(user_id, roles)``, which creates the user row and records the roles an
    administrator would have set from the console's access panel. Rows are cleaned up by id: the
    ``auth/*`` tables are deliberately not tenant-scoped.
    """
    created: list[tuple[str, str | None]] = []
    store = AuthSessionStore(db_conn)

    async def assign(user_id: str, roles: list[str], *, disabled: bool = False) -> str:
        email = f"{user_id}@example.com"
        resolved = await store.upsert_user(email=email, name=user_id, email_verified=True)
        user_id = resolved.user_id
        created.append((user_id, email))
        await store.update_user_access(user_id, roles=roles, disabled=disabled)
        return user_id

    yield assign

    with db_conn.write_sync("auth") as txn:
        for user_id, email in created:
            if txn.get(USERS, (user_id,)) is not None:
                txn.delete(USERS, (user_id,))
                if email:
                    txn.delete(ADDRESSES, (email.strip().lower(),))


def _request(db_conn):
    """The only thing ``_with_project_access`` takes off a request is the app's database."""
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db_conn)))


def _uid(label: str) -> str:
    return f"{label}-{uuid.uuid4().hex[:8]}"


# --- provenance: what may write a role ------------------------------------------------------------


async def test_directory_roles_land_on_roles_and_still_merge_into_groups(db_conn, directory):
    """Both halves at once: the new field carries the administrator's roles, and the old field keeps
    carrying what it always did — the IdP's groups *plus* those roles."""
    user_id = _uid("roled")
    user_id = await directory(user_id, ["reviewer"])

    outcome = await _with_project_access(
        _request(db_conn), Principal(user_id=user_id, tenant_key="t", groups=["idp-engineering"])
    )

    assert outcome.principal.roles == ["reviewer"]
    assert outcome.principal.groups == ["idp-engineering", "reviewer"]


async def test_an_identity_providers_group_never_becomes_a_role(db_conn, directory):
    """The whole reason the field is separate. A company whose OIDC group happens to be spelled like
    one of this project's roles — for any of the ordinary reasons a group gets named after a product
    — must not thereby confer it. Whoever administers that issuer is usually not whoever administers
    this project."""
    user_id = _uid("grouped")
    user_id = await directory(user_id, [])  # the administrator assigned nothing

    outcome = await _with_project_access(
        _request(db_conn), Principal(user_id=user_id, tenant_key="t", groups=["google-drive", "admin"])
    )

    assert outcome.principal.roles == []
    # `groups` is untouched: it is the IdP's to fill, and an agent segmenting on it still can.
    assert outcome.principal.groups == ["google-drive", "admin"]


async def test_roles_arriving_on_the_principal_are_overwritten_not_kept(db_conn, directory):
    """Sole-writer has to mean *overwrites*.

    A principal reaching here with roles already set — a provider bug, a third-party identity
    provider filling in a field that is not its to fill — must lose them, and must lose them
    precisely in the case the directory says the user is entitled to none. The tempting
    implementation returns the principal untouched when there are no roles to add, which saves a
    dataclass copy and hands that principal its own claims back.
    """
    user_id = _uid("forged")
    user_id = await directory(user_id, [])

    outcome = await _with_project_access(
        _request(db_conn), Principal(user_id=user_id, tenant_key="t", roles=["google-drive"])
    )

    assert outcome.principal.roles == []


async def test_the_directory_replaces_rather_than_adds_to_claimed_roles(db_conn, directory):
    """The same rule where the directory is non-empty: what the administrator recorded is the whole
    answer, not a set union with whatever arrived."""
    user_id = _uid("mixed")
    user_id = await directory(user_id, ["reviewer"])

    outcome = await _with_project_access(_request(db_conn), Principal(user_id=user_id, tenant_key="t", roles=["admin"]))

    assert outcome.principal.roles == ["reviewer"]


async def test_a_disabled_user_is_refused_before_roles_are_considered(db_conn, directory):
    """Unchanged, and asserted here because the roles branch now runs after it: an administrator who
    switched someone off means it whatever roles the row still carries."""
    user_id = _uid("disabled")
    user_id = await directory(user_id, ["reviewer"], disabled=True)

    outcome = await _with_project_access(_request(db_conn), Principal(user_id=user_id, tenant_key="t"))

    assert getattr(outcome, "status_code", None) == 403


# --- what reaches the agent -----------------------------------------------------------------------


def _turn(principal: Principal | None) -> TurnContext:
    return TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=RunAgentInput(
            thread_id="c1",
            run_id="r1",
            messages=[AguiUserMessage(id="u1", role="user", content="hi")],
            tools=[],
            context=[],
            state=None,
            forwarded_props=None,
        ),
        principal=principal,
    )


def test_user_context_carries_roles_and_groups_separately():
    context = user_context_from(
        _turn(Principal(user_id="u", tenant_key="t", groups=["eng", "reviewer"], roles=["reviewer"]))
    )

    assert context.roles == ["reviewer"]
    assert context.groups == ["eng", "reviewer"]


def test_user_context_roles_default_to_empty_without_a_principal():
    """An unauthenticated turn has no administrator-assigned anything. Empty rather than absent, so
    a caller can membership-test without a None check."""
    context = user_context_from(_turn(None))

    assert context.roles == []
    assert context.groups == []


async def test_an_unroled_users_groups_are_handed_back_untouched(db_conn, directory):
    """Regression guard on the migration itself. Adding `roles` must change nothing observable about
    `groups`, and the tidy implementation — always `sorted(set(...))` — quietly reorders an unroled
    user's IdP groups. Order carries no meaning, which is exactly why a reordering would go
    unnoticed until something downstream depended on it.
    """
    user_id = _uid("unroled")
    user_id = await directory(user_id, [])
    arrived = ["zeta", "alpha", "mu"]

    outcome = await _with_project_access(
        _request(db_conn), Principal(user_id=user_id, tenant_key="t", groups=list(arrived))
    )

    assert outcome.principal.groups == arrived
