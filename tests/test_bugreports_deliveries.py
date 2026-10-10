"""The ``bugreports`` delivery seam: a stored report is handed to the configured outlets in order,
each best-effort, none retried, and consent alone decides whether a delivery sees the transcript.

The three shipped deliveries are exercised against fake HTTP transports (``httpx.MockTransport``)
and, for the reviewer share, against the real sharing store — no network anywhere.
"""

from __future__ import annotations

import json

import httpx
import pytest
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi import HTTPException
from fastapi.testclient import TestClient
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import discover_extensions
from rb2.core.identity import Principal
from rb2.serve.app import build_fastapi_app
from rb2.serve.identity import get_principal
from rb2.web import WebChannel
from rb2.bugreports import (
    DeliveryResult,
    FiledReport,
    GitHubIssue,
    IssueDraft,
    ReviewerShare,
    SlackMessage,
    bugreports,
)
from rb2.bugreports.store import REPORTS
from rb2.shares.store import PENDING_SHARES

_STUB_STAMP = MemoryStamp(sdk="stub", version="1")


class StubAdapter:
    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="Paris is the capital")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


def _run(thread_id: str, text: str) -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


class Recorder:
    """A delivery that remembers what it was handed and answers what it was told to."""

    def __init__(self, result: DeliveryResult | None = None, *, fail: bool = False) -> None:
        self.result = result
        self.fail = fail
        self.calls: list[tuple[FiledReport, object, tuple]] = []

    async def __call__(self, report, transcript, *, prior):
        self.calls.append((report, transcript, tuple(prior)))
        if self.fail:
            raise RuntimeError("tracker is down")
        return self.result


def _app(db_conn, adapters, **options):
    extensions = discover_extensions()
    extensions["bugreports"] = bugreports(**options)
    return build_fastapi_app(adapters=adapters, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})


@pytest.fixture
def anon_env(tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")


def _report_row(db_conn, tenant: str, report_id: int) -> dict | None:
    with db_conn.read() as view:
        return view.get(REPORTS, (tenant, report_id))


# --- the seam itself ---------------------------------------------------------------------------------


def test_admission_policy_rejects_before_filing_or_delivery(db_conn, tenant, anon_env):
    class Refuse:
        max_description_chars = 2000

        async def validate(self, db, principal, report):
            assert db is db_conn
            assert principal.user_id == "alice"
            raise HTTPException(status_code=403, detail="consent requires a verified account")

    delivery = Recorder()
    app = _app(db_conn, {"stub": StubAdapter()}, deliveries=[delivery], policy=Refuse())
    with TestClient(app) as client:
        assert client.get("/api/config").json()["features"]["bugreports"]["max_chars"] == 2000
        response = client.post("/api/bug-reports", json={"description": "it broke"})
    assert response.status_code == 403
    assert delivery.calls == []
    with db_conn.read() as view:
        assert list(view.prefix(REPORTS, tenant)) == []


def test_deliveries_run_in_order_after_the_row_and_a_failure_costs_only_its_own_copy(db_conn, tenant, anon_env):
    """Decision 15, as built: filing succeeds on the commit; the outlets run afterwards, in the
    order given; one that raises is logged and skipped; the next still runs and sees the earlier
    results; the first tracker handle lands on the row as ``external_ref``."""
    first = Recorder(fail=True)
    second = Recorder(DeliveryResult(external_ref="https://tracker/1", summary="Issue #1"))
    third = Recorder(DeliveryResult(external_ref="https://other/9"))
    app = _app(db_conn, {"stub": StubAdapter()}, deliveries=[first, second, third])
    with TestClient(app) as client:
        response = client.post("/api/bug-reports", json={"kind": "bug", "description": "it broke"})
    assert response.status_code == 201
    body = response.json()
    assert body["external_ref"] == "https://tracker/1"

    assert len(first.calls) == len(second.calls) == len(third.calls) == 1
    report, transcript, prior = third.calls[0]
    assert isinstance(report, FiledReport)
    assert report.report_id == body["id"] and report.kind == "bug" and report.description == "it broke"
    assert report.filer.user_id == "alice" and report.tenant_id == tenant
    assert transcript is None
    assert prior == (None, second.result)  # the failed one's slot is None, in order

    row = _report_row(db_conn, tenant, body["id"])
    assert row["external_ref"] == "https://tracker/1"
    assert row["status"] == "new"


def test_without_consent_no_delivery_sees_a_transcript(db_conn, tenant, anon_env):
    recorder = Recorder()
    app = _app(db_conn, {"stub": StubAdapter()}, deliveries=[recorder])
    with TestClient(app) as client:
        client.post("/agui", json=_run("conv-1", "what is the capital of France"))
        response = client.post(
            "/api/bug-reports",
            json={"description": "wrong", "conversation_id": "conv-1", "include_conversation": False},
        )
    assert response.status_code == 201
    report, transcript, _ = recorder.calls[0]
    assert report.conversation_id == "conv-1" and report.include_conversation is False
    assert transcript is None


def test_with_consent_a_delivery_sees_the_tail_of_the_transcript(db_conn, tenant, anon_env):
    recorder = Recorder()
    app = _app(db_conn, {"stub": StubAdapter()}, deliveries=[recorder], max_transcript_turns=1)
    with TestClient(app) as client:
        client.post("/agui", json=_run("conv-2", "first question"))
        client.post("/agui", json=_run("conv-2", "what is the capital of France"))
        response = client.post(
            "/api/bug-reports",
            json={
                "description": "wrong",
                "conversation_id": "conv-2",
                "message_id": "m1",
                "include_conversation": True,
            },
        )
    assert response.status_code == 201
    report, transcript, _ = recorder.calls[0]
    assert report.include_conversation is True and report.message_id == "m1"
    assert transcript is not None and transcript.conversation_id == "conv-2"
    assert [(t.user, t.assistant) for t in transcript.turns] == [
        ("what is the capital of France", "Paris is the capital")
    ]
    assert transcript.as_text() == "User: what is the capital of France\nAssistant: Paris is the capital"
    assert _report_row(db_conn, tenant, response.json()["id"])["message_id"] == "m1"


def test_a_message_id_without_a_conversation_is_dropped_like_consent(db_conn, tenant, anon_env):
    app = _app(db_conn, {"stub": StubAdapter()})
    with TestClient(app) as client:
        response = client.post("/api/bug-reports", json={"description": "app is broken", "message_id": "m9"})
    assert response.status_code == 201
    assert _report_row(db_conn, tenant, response.json()["id"])["message_id"] is None


def test_the_default_extension_has_no_delivery_and_publishes_its_wording(db_conn, tenant, anon_env):
    app = _app(db_conn, {"stub": StubAdapter()}, consent_label="I confirm nothing here is confidential.")
    with TestClient(app) as client:
        config = client.get("/api/config").json()["features"]["bugreports"]
        response = client.post("/api/bug-reports", json={"description": "plain"})
    assert response.json()["external_ref"] is None
    assert config["consent_label"] == "I confirm nothing here is confidential."
    assert config["default_include_conversation"] is True
    assert config["max_chars"] == 10_000
    assert config["kinds"] == ["bug", "feedback"]


def test_bugreports_refuses_a_delivery_that_is_not_callable():
    with pytest.raises(TypeError):
        bugreports(deliveries=["not a delivery"])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        bugreports(max_transcript_turns=0)


# --- the shipped deliveries ------------------------------------------------------------------------------


def _filed(tenant: str, *, consent: bool, email: str | None = "alice@acme.com", verified: bool = True) -> FiledReport:
    from rb2.history.tables import now_utc

    return FiledReport(
        tenant_id=tenant,
        report_id=7,
        kind="bug",
        description="The export button does nothing",
        conversation_id="conv-x",
        message_id=None,
        include_conversation=consent,
        diagnostics={"url": "https://app/chat"},
        filer=Principal(user_id="alice", tenant_key=tenant, email=email, email_verified=verified),
        created_at=now_utc(),
    )


@pytest.mark.asyncio
async def test_github_issue_posts_the_template_and_reports_the_issue(tenant):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            201,
            json={
                "number": 12,
                "html_url": "https://github.com/acme/app/issues/12",
                "title": "t",
                "type": {"name": "Bug"},
            },
        )

    async def token():
        return "ghs_token"

    delivery = GitHubIssue(
        "acme/app",
        token,
        issue_types={"bug": "Bug"},
        conversation_url=lambda cid: f"https://app/conversation/{cid}",
        transport=httpx.MockTransport(handler),
    )
    from rb2.bugreports.delivery import Transcript, TranscriptTurn

    transcript = Transcript(conversation_id="conv-x", title=None, turns=(TranscriptTurn("hi", "hello"),))
    result = await delivery(_filed(tenant, consent=True), transcript, prior=())
    assert result == DeliveryResult(
        external_ref="https://github.com/acme/app/issues/12",
        summary="Issue #12",
        extra={"number": 12, "title": "t", "issue_type": "Bug"},
    )
    (request,) = seen
    assert request.url.path == "/repos/acme/app/issues"
    assert request.headers["authorization"] == "Bearer ghs_token"
    payload = json.loads(request.content)
    assert payload["labels"] == ["bug"] and payload["type"] == "Bug"
    assert payload["title"].startswith("Bug report: The export button")
    assert "https://app/conversation/conv-x" in payload["body"]
    assert "- url: https://app/chat" in payload["body"]


@pytest.mark.asyncio
async def test_github_issue_uses_the_drafter_and_falls_back_when_it_raises(tenant):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"number": 1, "html_url": "u", "title": json.loads(request.content)["title"]})

    async def token():
        return "t"

    async def drafter(report, transcript):
        nonlocal calls
        calls += 1
        if calls == 1:
            return IssueDraft(title="  Export   button dead  ", body="LLM body")
        raise RuntimeError("model down")

    delivery = GitHubIssue("acme/app", token, draft=drafter, transport=httpx.MockTransport(handler))
    drafted = await delivery(_filed(tenant, consent=False), None, prior=())
    assert drafted.extra["title"] == "Export button dead"
    fallen_back = await delivery(_filed(tenant, consent=False), None, prior=())
    assert fallen_back.extra["title"].startswith("Bug report:")


@pytest.mark.asyncio
async def test_github_issue_without_a_token_or_with_a_refusal_delivers_nothing(tenant):
    async def no_token():
        return None

    assert await GitHubIssue("acme/app", no_token)(_filed(tenant, consent=False), None, prior=()) is None

    async def token():
        return "t"

    refusing = GitHubIssue(
        "acme/app", token, transport=httpx.MockTransport(lambda r: httpx.Response(422, json={"message": "no label"}))
    )
    with pytest.raises(httpx.HTTPStatusError):
        await refusing(_filed(tenant, consent=False), None, prior=())


@pytest.mark.asyncio
async def test_slack_message_mentions_the_reporter_and_links_the_prior_issue(tenant):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/users.lookupByEmail"):
            return httpx.Response(200, json={"ok": True, "user": {"id": "U123"}})
        return httpx.Response(200, json={"ok": True, "ts": "1.2"})

    async def token():
        return "xoxb"

    delivery = SlackMessage(
        "feedback", token, conversation_url=lambda cid: f"https://app/c/{cid}", transport=httpx.MockTransport(handler)
    )
    result = await delivery(
        _filed(tenant, consent=True),
        None,
        prior=(DeliveryResult(external_ref="https://github.com/acme/app/issues/12", summary="Issue #12"),),
    )
    assert result == DeliveryResult(summary="posted to #feedback", extra={"ts": "1.2"})
    post = json.loads(seen[-1].content)
    assert post["channel"] == "#feedback"
    assert "<@U123> (alice@acme.com)" in post["text"]
    assert "<https://app/c/conv-x|View conversation>" in post["text"]
    assert "<https://github.com/acme/app/issues/12|Issue #12>" in post["text"]


@pytest.mark.asyncio
async def test_slack_message_reports_a_refusal_as_a_failure(tenant):
    async def token():
        return "xoxb"

    delivery = SlackMessage(
        "#feedback",
        token,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": False, "error": "channel_not_found"})),
    )
    with pytest.raises(RuntimeError, match="channel_not_found"):
        await delivery(_filed(tenant, consent=False), None, prior=())


@pytest.mark.asyncio
async def test_reviewer_share_parks_a_read_invite_per_reviewer_only_with_consent(db_conn, tenant):
    from rb2.core.store import AguiStore

    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, "conv-x", user_id="alice")
    delivery = ReviewerShare(["qa@acme.com", "Dev@acme.com", "alice@acme.com", "qa@acme.com"]).bind(db_conn)
    assert delivery.emails == ("qa@acme.com", "dev@acme.com", "alice@acme.com")

    assert await delivery(_filed(tenant, consent=False), None, prior=()) is None
    with db_conn.read() as view:
        assert view.prefix(PENDING_SHARES, tenant, "conv-x") == []

    result = await delivery(_filed(tenant, consent=True), None, prior=())
    assert result.extra == {"shared": 2}  # the filer's own address is skipped
    with db_conn.read() as view:
        parked = {key[2]: row for key, row in view.prefix(PENDING_SHARES, tenant, "conv-x")}
    assert set(parked) == {"qa@acme.com", "dev@acme.com"}
    assert all(row["permission"] == "read" and row["granted_by"] == "alice" for row in parked.values())


@pytest.mark.asyncio
async def test_reviewer_share_skips_a_filer_who_cannot_share(db_conn, tenant):
    """An anonymous or unverified filer has no identity to share as — the report is still filed,
    the share is skipped."""
    delivery = ReviewerShare(["qa@acme.com"]).bind(db_conn)
    unverified = _filed(tenant, consent=True, verified=False)
    assert await delivery(unverified, None, prior=()) is None
    unbound = ReviewerShare(["qa@acme.com"])
    assert await unbound(_filed(tenant, consent=True), None, prior=()) is None
    with pytest.raises(ValueError):
        ReviewerShare([" "])


def test_reviewer_share_is_bound_by_the_extension_lifespan(db_conn, tenant, monkeypatch):
    """Configured in ``main`` before any database exists, the delivery gets its handle from the
    extension, end to end: a consented report parks the invites."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    delivery = ReviewerShare(["qa@acme.com"])
    app = _app(db_conn, {"stub": StubAdapter()}, deliveries=[delivery])
    verified = Principal(user_id="alice", tenant_key=tenant, email="alice@acme.com", email_verified=True)
    app.dependency_overrides[get_principal] = lambda: verified
    with TestClient(app) as client:
        client.post("/agui", json=_run("conv-r", "hello"))
        response = client.post(
            "/api/bug-reports",
            json={"description": "broken", "conversation_id": "conv-r", "include_conversation": True},
        )
    assert response.status_code == 201
    with db_conn.read() as view:
        assert [key[2] for key, _ in view.prefix(PENDING_SHARES, tenant, "conv-r")] == ["qa@acme.com"]
