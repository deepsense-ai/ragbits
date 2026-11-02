"""[ADR 0103] The permissions store: the combination rule, the catalog, and the writes.

The rule is one pure function and most of these tests are about it; the rest pin what the store
does around it — a deleted scope leaves no dangling reference, a stored mapping replaces the
declared default, and a write that would lock the acting administrator out is rolled back.
"""

from __future__ import annotations

import pytest
from rb2.core.principal import Principal
from rb2.permissions import (
    ADMIN_ROLE,
    ADMIN_SCOPE,
    Declarations,
    LockoutError,
    PermissionsError,
    PermissionStore,
    combine,
)
from rb2.permissions.store import ROLE_SCOPES, SCOPES, USER_SCOPES, erase_tenant

DECLARED = Declarations.build(
    scopes=[("reports:read", "Read reports"), ("tools:hubspot", "HubSpot tools"), "search:all"],
    roles={"manager": ["reports:read"], "staff": ["search:all"]},
    role_names=["reviewer"],
)


def _principal(tenant: str, user_id: str = "alice", roles: list[str] | None = None, **kw) -> Principal:
    return Principal(user_id=user_id, tenant_key=tenant, roles=roles or [], **kw)


# --- the rule ------------------------------------------------------------------------------------


def test_union_of_roles_and_grants_minus_denies_within_the_catalog():
    catalog = {"a", "b", "c", "d"}
    role_scopes = {"r1": {"a"}, "r2": {"b", "zzz"}}
    assert combine(catalog, role_scopes, ["r1", "r2"], grants=["c"], denies=["b"]) == {"a", "c"}


def test_a_deny_wins_over_a_role_and_over_a_grant():
    catalog = {"a"}
    assert combine(catalog, {"r": {"a"}}, ["r"], grants=["a"], denies=["a"]) == frozenset()


def test_a_scope_outside_the_catalog_is_never_held():
    """Removing a scope from the catalog is the one revocation that reaches every mapping and
    every grant at once, without touching their rows."""
    assert combine({"a"}, {"r": {"a", "gone"}}, ["r"], grants=["gone"]) == {"a"}


def test_an_unmapped_role_confers_nothing():
    assert combine({"a"}, {}, ["r"]) == frozenset()


# --- declarations ----------------------------------------------------------------------------------


def test_declarations_always_carry_the_admin_scope_and_its_default_role():
    declared = Declarations.build()
    assert declared.scopes[ADMIN_SCOPE].declared is True
    assert declared.role_scopes == {ADMIN_ROLE: {ADMIN_SCOPE}}
    assert declared.role_names == (ADMIN_ROLE,)


def test_declarations_keep_role_names_in_order_without_duplicates():
    assert DECLARED.role_names == (ADMIN_ROLE, "manager", "staff", "reviewer")


@pytest.mark.parametrize("bad", ["Reports", "reports read", "", ":x", "a" * 65, 7])
def test_a_malformed_scope_id_is_refused_at_registration(bad):
    with pytest.raises(PermissionsError):
        Declarations.build(scopes=[bad])


def test_a_role_mapping_to_an_undeclared_scope_is_refused_at_registration():
    with pytest.raises(PermissionsError, match="undeclared"):
        Declarations.build(scopes=["a"], roles={"r": ["b"]})


# --- the store -------------------------------------------------------------------------------------


async def test_effective_scopes_come_from_roles_grants_and_denies(db, tenant):
    store = PermissionStore(db, DECLARED)
    await store.aset_user_scopes(tenant, "alice", grants=["tools:hubspot"], denies=["search:all"])

    held = await store.aeffective_scopes(_principal(tenant, roles=["manager", "staff"]))

    assert held == {"reports:read", "tools:hubspot"}


async def test_the_admin_role_holds_the_admin_scope_by_default(db, tenant):
    store = PermissionStore(db, DECLARED)
    assert ADMIN_SCOPE in await store.aeffective_scopes(_principal(tenant, roles=[ADMIN_ROLE]))
    assert ADMIN_SCOPE not in await store.aeffective_scopes(_principal(tenant, roles=["manager"]))


async def test_the_anonymous_principal_holds_the_whole_catalog(db, tenant):
    """What the no-auth escape hatch means everywhere else in ragbits, and what the reference
    application did under ``AUTH=disabled``."""
    store = PermissionStore(db, DECLARED)
    await store.aadd_scope(tenant, "custom:one", "")
    held = await store.aeffective_scopes(_principal(tenant, user_id="dev", anonymous=True))
    assert held == set(await store.acatalog(tenant))
    assert "custom:one" in held


async def test_a_stored_role_mapping_replaces_the_declared_default(db, tenant):
    store = PermissionStore(db, DECLARED)
    manager = _principal(tenant, roles=["manager"])
    assert await store.aeffective_scopes(manager) == {"reports:read"}

    await store.aset_role_scopes(tenant, "manager", ["tools:hubspot"])
    assert await store.aeffective_scopes(manager) == {"tools:hubspot"}

    assert await store.aclear_role_scopes(tenant, "manager") is True
    assert await store.aeffective_scopes(manager) == {"reports:read"}
    assert await store.aclear_role_scopes(tenant, "manager") is False


async def test_a_custom_scope_joins_the_catalog_and_can_be_mapped(db, tenant):
    store = PermissionStore(db, DECLARED)
    scope = await store.aadd_scope(tenant, "custom:x", "A custom one")
    assert scope.declared is False
    assert (await store.acatalog(tenant))["custom:x"].description == "A custom one"
    await store.aset_role_scopes(tenant, "reviewer", ["custom:x"])
    assert await store.aeffective_scopes(_principal(tenant, roles=["reviewer"])) == {"custom:x"}


async def test_a_duplicate_or_declared_scope_id_is_refused(db, tenant):
    store = PermissionStore(db, DECLARED)
    await store.aadd_scope(tenant, "custom:x", "")
    with pytest.raises(PermissionsError, match="already exists"):
        await store.aadd_scope(tenant, "custom:x", "")
    with pytest.raises(PermissionsError, match="already exists"):
        await store.aadd_scope(tenant, "reports:read", "")


async def test_removing_a_scope_removes_every_reference_in_the_same_transaction(db, tenant):
    store = PermissionStore(db, DECLARED)
    await store.aadd_scope(tenant, "custom:x", "")
    await store.aset_role_scopes(tenant, "reviewer", ["custom:x", "reports:read"])
    await store.aset_user_scopes(tenant, "bob", grants=["custom:x"], denies=["reports:read"])
    await store.aset_user_scopes(tenant, "carol", grants=[], denies=["custom:x"])

    assert await store.aremove_scope(tenant, "custom:x") is True

    assert (await store.arole_scopes(tenant))["reviewer"] == {"reports:read"}
    assert await store.auser_scopes(tenant, "bob") == (frozenset(), {"reports:read"})
    # carol's row named nothing else, so it is gone rather than left empty
    assert await store.auser_scopes(tenant, "carol") == (frozenset(), frozenset())
    assert await store.aall_user_scopes(tenant) == [("bob", frozenset(), frozenset({"reports:read"}))]
    assert await store.aremove_scope(tenant, "custom:x") is False


async def test_a_declared_scope_cannot_be_removed(db, tenant):
    store = PermissionStore(db, DECLARED)
    with pytest.raises(PermissionsError, match="declared by the application"):
        await store.aremove_scope(tenant, "reports:read")


async def test_an_unknown_scope_in_a_mapping_or_assignment_is_refused(db, tenant):
    store = PermissionStore(db, DECLARED)
    with pytest.raises(PermissionsError, match="unknown scope"):
        await store.aset_role_scopes(tenant, "reviewer", ["nope:x"])
    with pytest.raises(PermissionsError, match="unknown scope"):
        await store.aset_user_scopes(tenant, "bob", grants=["nope:x"], denies=[])
    assert await store.arole_scopes(tenant) == dict(DECLARED.role_scopes)  # nothing stored


async def test_a_scope_both_granted_and_denied_is_refused(db, tenant):
    store = PermissionStore(db, DECLARED)
    with pytest.raises(PermissionsError, match="both granted and denied"):
        await store.aset_user_scopes(tenant, "bob", grants=["reports:read"], denies=["reports:read"])


async def test_an_empty_assignment_deletes_the_row(db, tenant):
    store = PermissionStore(db, DECLARED)
    await store.aset_user_scopes(tenant, "bob", grants=["reports:read"], denies=[])
    await store.aset_user_scopes(tenant, "bob", grants=[], denies=[])
    assert await store.aall_user_scopes(tenant) == []


async def test_a_write_that_would_lock_the_actor_out_is_rolled_back(db, tenant):
    store = PermissionStore(db, DECLARED)
    admin = _principal(tenant, user_id="root", roles=[ADMIN_ROLE])

    with pytest.raises(LockoutError):
        await store.aset_role_scopes(tenant, ADMIN_ROLE, ["reports:read"], actor=admin)
    assert (await store.arole_scopes(tenant))[ADMIN_ROLE] == {ADMIN_SCOPE}  # rolled back

    with pytest.raises(LockoutError):
        await store.aset_user_scopes(tenant, "root", grants=[], denies=[ADMIN_SCOPE], actor=admin)
    assert await store.auser_scopes(tenant, "root") == (frozenset(), frozenset())

    # Another administrator's standing is theirs to change; only the actor's own is guarded.
    await store.aset_user_scopes(tenant, "other-admin", grants=[], denies=[ADMIN_SCOPE], actor=admin)
    assert await store.auser_scopes(tenant, "other-admin") == (frozenset(), {ADMIN_SCOPE})


async def test_a_directly_granted_admin_survives_clearing_the_admin_role(db, tenant):
    store = PermissionStore(db, DECLARED)
    admin = _principal(tenant, user_id="root", roles=[ADMIN_ROLE])
    await store.aset_user_scopes(tenant, "root", grants=[ADMIN_SCOPE], denies=[], actor=admin)
    await store.aset_role_scopes(tenant, ADMIN_ROLE, [], actor=admin)  # allowed: the grant still holds
    assert await store.aeffective_scopes(admin) == {ADMIN_SCOPE}


async def test_tenants_do_not_see_each_others_rows(db, tenant):
    other = tenant + "-other"
    store = PermissionStore(db, DECLARED)
    await store.aadd_scope(tenant, "custom:x", "")
    await store.aset_role_scopes(tenant, "reviewer", ["custom:x"])
    await store.aset_user_scopes(tenant, "bob", grants=["reports:read"], denies=[])

    assert "custom:x" not in await store.acatalog(other)
    assert await store.arole_scopes(other) == dict(DECLARED.role_scopes)
    assert await store.aeffective_scopes(_principal(other, user_id="bob", roles=["reviewer"])) == frozenset()


async def test_tenant_erase_sweeps_every_permissions_row(db, tenant):
    store = PermissionStore(db, DECLARED)
    await store.aadd_scope(tenant, "custom:x", "")
    await store.aset_role_scopes(tenant, "reviewer", ["custom:x"])
    await store.aset_user_scopes(tenant, "bob", grants=["custom:x"], denies=[])

    with db.write_sync("permissions", replicate=False) as txn:
        counts = erase_tenant(txn, tenant)

    assert counts == {"scopes": 1, "role_scopes": 1, "user_scopes": 1, "account_access": 0}
    with db.read() as view:
        assert view.prefix(SCOPES, tenant) == []
        assert view.prefix(ROLE_SCOPES, tenant) == []
        assert view.prefix(USER_SCOPES, tenant) == []
