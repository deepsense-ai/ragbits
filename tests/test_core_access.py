"""The ``AccessPolicy`` seam (ADR 0059): how core asks who may reach a conversation once the
sharing implementation lives in an extension.

Core resolves **one** policy from the installed extensions — at most one contributor, exactly like
``identity`` (ADR 0039) — and falls back to owner-only when nothing contributes. These tests are
the core half of the shares extraction: they must hold with ``rb2-shares`` uninstalled, which is
the configuration every deployment that does not want sharing runs.

The extension half lives in ``test_shares_extension.py``; the sharing behaviour itself is
``test_serve_shares.py``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.core.access import AccessPolicy, OwnerOnlyAccess, resolve_access
from rb2.core.extension import Extension, Policy
from rb2.core.identity import Principal
from rb2.core.store import AguiStore, Permission
from rb2.history.blobs import RecordBlobStore, record_blob_refs
from rb2.history.retention import delete_tenant
from rb2.serve.app import build_fastapi_app
from rb2.serve.routes import api_endpoints

_EMBED_SECRET = "test-access-secret"


def _principal(user_id: str = "bob", tenant: str = "t", *, anonymous: bool = False) -> Principal:
    return Principal(user_id=user_id, tenant_key=tenant, anonymous=anonymous)


# --- the default policy --------------------------------------------------------------------------


def test_owner_only_policy_grants_write_to_the_owner(db_conn):
    """With no sharing extension installed, an owner still has full reach — this is the branch the
    anonymous principal already took, promoted to the default for everyone."""
    assert OwnerOnlyAccess().permission(db_conn, _principal(), "c1", is_owner=True) is Permission.WRITE


def test_owner_only_policy_denies_everyone_else(db_conn):
    assert OwnerOnlyAccess().permission(db_conn, _principal(), "c1", is_owner=False) is Permission.NONE


def test_owner_only_policy_hides_every_blob_from_a_non_owner(db_conn):
    """Blob visibility is a share-derived affordance; without shares there is nothing to derive."""
    assert OwnerOnlyAccess().blob_is_visible(db_conn, _principal(), "blob://deadbeef") is False


# --- resolving the slot --------------------------------------------------------------------------


def _ext(ext_id: str, policy: AccessPolicy | None = None) -> Extension:
    return Extension(id=ext_id, policy=Policy(access=(lambda: policy) if policy is not None else None))


def test_no_access_contributor_resolves_to_owner_only(db_conn):
    resolved = resolve_access({"feedback": _ext("feedback")})
    assert isinstance(resolved, OwnerOnlyAccess)


def test_one_access_contributor_is_used_as_the_policy(db_conn):
    policy = OwnerOnlyAccess()
    assert resolve_access({"shares": _ext("shares", policy), "feedback": _ext("feedback")}) is policy


def test_two_access_contributors_refuse_the_boot_naming_both(db_conn):
    """Which policy wins is a security decision, and the alphabetical rule the rest of the
    extension system runs on is exactly the wrong tiebreak — so two contributors is a boot error,
    the same answer ``resolve_identity`` gives."""
    with pytest.raises(ValueError) as excinfo:
        resolve_access({"shares": _ext("shares", OwnerOnlyAccess()), "other": _ext("other", OwnerOnlyAccess())})
    assert "shares" in str(excinfo.value) and "other" in str(excinfo.value)


# --- core with no sharing installed ---------------------------------------------------------------


@pytest.fixture
def stub_adapter():
    from ag_ui.core import (
        RunFinishedEvent,
        RunStartedEvent,
        TextMessageContentEvent,
        TextMessageEndEvent,
        TextMessageStartEvent,
    )
    from rb2.core.adapter import AppCut, MemoryStamp

    class StubAdapter:
        sdk = "stub"

        def stream(self, ctx):
            return self._gen(ctx)

        async def _gen(self, ctx):
            yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            yield TextMessageStartEvent(message_id="m1", role="assistant")
            yield TextMessageContentEvent(message_id="m1", delta="hi")
            yield TextMessageEndEvent(message_id="m1")
            ctx.memory_outcome = AppCut(full=b"[]", stamp=MemoryStamp(sdk="stub", version="1"))
            ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
            ctx.provider, ctx.model = "stub", "stub-1"
            yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)

    return StubAdapter()


def _run(thread_id: str, text: str = "hello") -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


def _bearer(user_id: str, tenant: str) -> dict[str, str]:
    return signed_user_headers(user_id, tenant)


def _without_shares() -> dict[str, Extension]:
    """Every installed extension except ``shares`` — a deployment that did not install the wheel."""
    from rb2.core.extension import discover_extensions

    return {ext_id: ext for ext_id, ext in discover_extensions().items() if ext_id != "shares"}


@pytest.fixture
def shareless_client(db_conn, tenant, monkeypatch, stub_adapter):
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn, extensions=_without_shares())
    with TestClient(app) as client:
        yield client


def test_a_conversation_is_unreachable_by_a_non_owner_without_shares(shareless_client, tenant):
    shareless_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    assert (
        shareless_client.get(
            "/api/conversations/replay", params={"conversation_id": "c1"}, headers=_bearer("bob", tenant)
        ).status_code
        == 404
    )


def test_a_blob_is_unreachable_by_a_non_owner_without_shares(shareless_client, db_conn, tenant):
    shareless_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    ref = RecordBlobStore(db_conn).put(b"private artifact", "text/plain", tenant_id=tenant)
    with db_conn.write_sync("core") as txn:
        record_blob_refs(txn, tenant, "c1", [ref], link=True)
    blob_id = ref.removeprefix("blob://")
    assert shareless_client.get(f"/blobs/{blob_id}", headers=_bearer("bob", tenant)).status_code == 404


def test_the_conversation_list_carries_only_owned_rows_without_shares(shareless_client, tenant):
    shareless_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    payload = shareless_client.get("/api/conversations", headers=_bearer("alice", tenant)).json()
    assert payload["conversations"]
    assert all(row["owned"] and row["permission"] == "write" for row in payload["conversations"])


def test_the_anonymous_principal_never_consults_the_policy(db_conn, tenant, monkeypatch, stub_adapter):
    """The no-auth escape hatch must behave identically whether or not a policy is installed: core
    short-circuits on ``principal.anonymous`` before asking, so sharing can never widen (or
    narrow) what the synthetic dev principal reaches."""

    class ExplodingAccess:
        def permission(self, db, principal, conversation_id, *, is_owner):
            raise AssertionError("the policy must not be consulted for an anonymous principal")

        def blob_is_visible(self, db, principal, blob_ref):
            raise AssertionError("the policy must not be consulted for an anonymous principal")

    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    extensions = dict(_without_shares())
    extensions["shares"] = Extension(id="shares", policy=Policy(access=lambda: ExplodingAccess()))
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn, extensions=extensions)
    with TestClient(app) as client:
        client.post("/agui", json=_run("c1"))
        assert client.get("/api/conversations/replay", params={"conversation_id": "c1"}).status_code == 200


def test_a_policy_that_raises_never_degrades_to_a_grant(db_conn, tenant, monkeypatch, stub_adapter):
    """Fail closed: a policy that blows up refuses the turn rather than being caught into a
    grant. The conversation must be left with no turn recorded by the refused writer."""

    class BrokenAccess:
        def permission(self, db, principal, conversation_id, *, is_owner):
            raise RuntimeError("policy backend is down")

        def blob_is_visible(self, db, principal, blob_ref):
            raise RuntimeError("policy backend is down")

    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    extensions = dict(_without_shares())
    extensions["shares"] = Extension(id="shares", policy=Policy(access=lambda: BrokenAccess()))
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn, extensions=extensions)
    with TestClient(app) as client:
        client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
        before = len(AguiStore(db_conn).load_events(tenant, "c1"))
        # A second, non-owning writer: the policy is consulted and explodes. The invariant is that
        # *no turn lands* — not that the exception reaches the client. A pre-stream refusal is
        # caught by the web channel and delivered as a RUN_ERROR (`rb2/web/__init__.py`), which
        # is correct: a channel has one rendering path for "this turn did not happen".
        client.post("/agui", json=_run("c1"), headers=_bearer("bob", tenant))
        assert len(AguiStore(db_conn).load_events(tenant, "c1")) == before


# --- tenant erase reaches extension namespaces (ADR 0059) -----------------------------------------


def test_deleting_a_tenant_sweeps_every_extension_namespace(db_conn, tenant, tenant2):
    """``delete_tenant`` swept core tables only, so an extension's rows outlived the tenant that
    owned them. With the sharing tables now in ``shares/*`` that would have been a regression, so
    the tenant path grows the same seam the conversation path has had."""
    from rb2.db import ModuleHandle

    probe = ModuleHandle("shares").table("conversation_shares", key=("tenant", "conversation_id", "grantee_user_id"))
    for scope in (tenant, tenant2):
        with db_conn.write_sync("shares") as txn:
            txn.put(probe, (scope, "c1", "bob"), {"permission": "read"})

    def _erase(txn, tenant_id: str) -> dict[str, int]:
        return {"conversation_shares": txn.delete_prefix(probe, tenant_id)}

    counts = delete_tenant(db_conn, tenant, extension_erasers={"shares": _erase})

    assert counts["conversation_shares"] == 1
    with db_conn.read() as view:
        assert view.prefix(probe, tenant) == []
        assert len(view.prefix(probe, tenant2)) == 1  # another tenant's rows are untouched


def test_an_extension_tenant_hook_that_raises_aborts_the_whole_tenant_erase(db_conn, tenant):
    """Matches ``erase_conversation``'s established semantic: every hook runs inside the caller's
    one write transaction, so a raising hook aborts core's own deletes too. The two erase paths
    must not disagree about atomicity."""
    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, "c1", user_id="alice")

    def _boom(txn, tenant_id: str) -> dict[str, int]:
        raise RuntimeError("extension sweep failed")

    with pytest.raises(RuntimeError):
        delete_tenant(db_conn, tenant, extension_erasers={"shares": _boom})

    # The core row the erase would have removed is still there — nothing was half-deleted.
    assert AguiStore(db_conn).get_conversation(tenant, "c1") is not None


# --- packaging -----------------------------------------------------------------------------------


def test_the_shares_entry_point_declares_the_shares_id():
    from rb2.core.extension import discover_extensions

    shares = discover_extensions()["shares"]
    assert shares.id == "shares"
    assert shares.schema is not None
    assert shares.on_erase is not None
    assert shares.access is not None


def test_the_shares_module_is_owned_by_the_ragbits_shares_distribution():
    from rb2.core.schemas import schema_owners

    assert schema_owners()["shares"] == "rb2-shares"


def test_disabling_shares_leaves_the_server_bootable_and_owner_only(db_conn, tenant, monkeypatch, stub_adapter):
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn, extensions=_without_shares())
    # `app.routes` is not flat: FastAPI 0.140 keeps each `include_router` as an `_IncludedRouter`
    # wrapper with no `.path`, so the house walker is what sees an extension's routes at all.
    paths = {path for path, _method in api_endpoints(app.routes)}
    assert "/api/conversations/shares" not in paths
    assert "/api/share-links/{token}" not in paths
    with TestClient(app) as client:
        client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
        assert (
            client.get(
                "/api/conversations/replay", params={"conversation_id": "c1"}, headers=_bearer("bob", tenant)
            ).status_code
            == 404
        )


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
