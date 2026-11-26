"""The request-free half of the identity seam (ADR 0186): a channel with no HTTP request from the
person — a Slack message, a webhook — resolves who a message is for through the runtime, and the
identity contributor answers with the same three-valued outcome the HTTP chain uses.

What is worth pinning is the chain's shape, not any contributor's rules (those are the contributor's
tests): the contribution's factory is built over the app's database by the runtime; a runtime with
no contributor answers ``Absent`` and refuses a link; the no-auth hatch is the same object on both chains
and answers last, so a real contributor's ``Rejected`` still wins over it; and a resolver that steps
off the three-valued contract is refused loudly rather than falling through.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from rb2.core.extension import Extension, Policy
from rb2.core.identity import (
    Absent,
    IdentityContribution,
    LinkRefused,
    Principal,
    Rejected,
    Resolved,
    dev_principal,
    resolve_linked_identity,
)
from rb2.core.runtime import AgentRuntime
from rb2.serve.app import build_fastapi_app

ALICE = Principal(user_id="acct_alice", tenant_key="acme.example", email="alice@acme.example", email_verified=True)


class FakeLinked:
    """A contributor's request-free resolver: a dict of links, a set of disabled subjects."""

    def __init__(self, links: dict[tuple[str, str], Principal] | None = None, *, disabled: set[str] = frozenset()):
        self.links = dict(links or {})
        self.disabled = set(disabled)
        self.built_over: list = []

    async def principal_for(self, provider: str, subject: str):
        if subject in self.disabled:
            return Rejected("User access is disabled", status_code=403)
        principal = self.links.get((provider, subject))
        return Resolved(principal) if principal is not None else Absent()

    async def link(self, *, user_id, tenant_key, provider, subject, email, email_verified) -> None:
        if subject == "taken":
            raise LinkRefused("That Slack account already proves a different user here.")
        self.links[(provider, subject)] = Principal(
            user_id=user_id, tenant_key=tenant_key, email=email, email_verified=email_verified
        )

    async def unlink(self, *, user_id: str, provider: str) -> int:
        before = len(self.links)
        self.links = {k: v for k, v in self.links.items() if not (k[0] == provider and v.user_id == user_id)}
        return before - len(self.links)


class NoCredential:
    """An HTTP provider that never recognizes anyone — there so the app has one, since a server whose
    identity extension contributes no provider at all serves without sign-in (the hatch)."""

    async def resolve(self, request):
        return Absent()


def _contributor(fake: FakeLinked) -> Extension:
    def factory(db):
        fake.built_over.append(db)
        return fake

    return Extension(
        id="idp",
        policy=Policy(identity=lambda: IdentityContribution(providers=(NoCredential(),), linked_identities=factory)),
    )


@pytest.fixture
def no_hatch(monkeypatch):
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)


@pytest.fixture
def hatch(monkeypatch):
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.delenv("BASE_URL", raising=False)  # a local origin, so the hatch may construct


def test_the_runtime_resolves_links_and_records_them_through_the_contribution(db_conn, no_hatch):
    fake = FakeLinked({("slack", "T1:U1"): ALICE})
    app = build_fastapi_app(adapters={}, extensions={"idp": _contributor(fake)}, db=db_conn)
    with TestClient(app):
        runtime: AgentRuntime = app.state.runtime
        assert asyncio.run(runtime.principal_for_identity("slack", "T1:U1")) == Resolved(ALICE)
        # The factory ran over the app's own database, once per lifespan, on first use.
        assert fake.built_over == [app.state.db]
        assert asyncio.run(runtime.principal_for_identity("slack", "T1:U9")) == Absent()

        asyncio.run(
            runtime.link_identity(
                user_id="acct_bob",
                tenant_key="acme.example",
                provider="slack",
                subject="T1:U2",
                email="bob@acme.example",
                email_verified=True,
            )
        )
        resolved = asyncio.run(runtime.principal_for_identity("slack", "T1:U2"))
        assert isinstance(resolved, Resolved) and resolved.principal.user_id == "acct_bob"
        # A refusal is the contributor's, with its reason, and reaches the caller as-is.
        with pytest.raises(LinkRefused, match="different user"):
            asyncio.run(
                runtime.link_identity(
                    user_id="acct_bob",
                    tenant_key="acme.example",
                    provider="slack",
                    subject="taken",
                    email=None,
                    email_verified=False,
                )
            )
        assert asyncio.run(runtime.unlink_identity(user_id="acct_bob", provider="slack")) == 1
        assert asyncio.run(runtime.principal_for_identity("slack", "T1:U2")) == Absent()


async def test_no_contributor_means_absent_and_a_refused_link(db_conn, no_hatch):
    # A runtime with no identity at all. (A server built that way serves without sign-in, so its
    # chain ends in the hatch — the two tests below.)
    runtime = AgentRuntime(db=db_conn, adapters={}, extensions={})
    assert await runtime.principal_for_identity("slack", "T1:U1") == Absent()
    with pytest.raises(LinkRefused, match="No identity extension"):
        await runtime.link_identity(
            user_id="x", tenant_key="x", provider="slack", subject="s", email=None, email_verified=False
        )


def test_the_hatch_is_the_same_object_on_both_chains_and_answers_last(db_conn, hatch):
    fake = FakeLinked({("slack", "T1:U1"): ALICE}, disabled={"T1:OFF"})
    app = build_fastapi_app(adapters={}, extensions={"idp": _contributor(fake)}, db=db_conn)
    with TestClient(app):
        runtime: AgentRuntime = app.state.runtime
        # One NoAuthProvider instance ends the HTTP chain and the request-free chain alike.
        assert app.state.identity_providers[-1] is runtime.linked_identities[-1]
        # The contributor answers first: a real link resolves, a disabled account is refused — and
        # the refusal ends the walk, so the hatch never hands a switched-off user the dev principal.
        assert asyncio.run(runtime.principal_for_identity("slack", "T1:U1")) == Resolved(ALICE)
        rejected = asyncio.run(runtime.principal_for_identity("slack", "T1:OFF"))
        assert isinstance(rejected, Rejected) and rejected.status_code == 403
        # Nobody linked: the hatch answers, exactly as it does for a browser with no cookie.
        assert asyncio.run(runtime.principal_for_identity("slack", "T1:U9")) == Resolved(dev_principal())


def test_the_hatch_alone_hands_out_the_dev_principal_and_refuses_to_link(db_conn, hatch):
    app = build_fastapi_app(adapters={}, extensions={}, db=db_conn)
    with TestClient(app):
        runtime: AgentRuntime = app.state.runtime
        resolved = asyncio.run(runtime.principal_for_identity("slack", "T1:U1"))
        assert resolved == Resolved(dev_principal()) and resolved.principal.anonymous
        with pytest.raises(LinkRefused, match="RAGBITS_AUTH_DISABLED"):
            asyncio.run(
                runtime.link_identity(
                    user_id="x", tenant_key="x", provider="slack", subject="s", email=None, email_verified=False
                )
            )
        assert asyncio.run(runtime.unlink_identity(user_id="x", provider="slack")) == 0


async def test_the_walk_is_three_valued_and_refuses_an_off_contract_answer():
    class Lies:
        async def principal_for(self, provider, subject):
            return None  # the shape the three-valued outcome exists to outlaw

    assert await resolve_linked_identity([], "slack", "T1:U1") == Absent()
    absent_then_hit = [FakeLinked(), FakeLinked({("slack", "T1:U1"): ALICE})]
    assert await resolve_linked_identity(absent_then_hit, "slack", "T1:U1") == Resolved(ALICE)
    with pytest.raises(TypeError, match="not an IdentityOutcome"):
        await resolve_linked_identity([Lies()], "slack", "T1:U1")
