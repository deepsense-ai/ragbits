"""The report excerpt (ADR 0185): the selected turns copied into a conversation of their own, under an
allowlist, shared with the reviewers instead of the source, and listed in the filer's Reports section.

The policy is exercised on a fixture holding every event an application is known to persist; the share,
the preview, the erase and the pin that makes an excerpt read-only run through the real app.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from dataclasses import dataclass, field
from datetime import timedelta

import httpx
import pytest
from ag_ui.core import (
    RunAgentInput,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from rb2.bugreports import (
    EXCERPT_SDK,
    ExcerptError,
    ExcerptEvents,
    ExcerptPolicy,
    ExcerptRule,
    FiledReport,
    GitHubIssue,
    IssueDraft,
    ReportExcerptBuilder,
    ReviewerShare,
    SlackMessage,
    bugreports,
)
from rb2.bugreports import router as router_module
from rb2.bugreports.deliveries import template_draft
from rb2.bugreports.delivery import DeliveryResult
from rb2.bugreports.excerpt import OTHER_AUTHOR, PROVENANCE_KEY, ExcerptTurn
from rb2.bugreports.section import DELETE_HINT, ReportsSectionHooks
from rb2.bugreports.store import EXCERPTS, EXCERPTS_BY_ID, REPORTS, excerpt_dependents
from rb2.bugreports.transcript import TurnSelection
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import discover_extensions
from rb2.core.identity import Principal
from rb2.core.runtime import AgentRuntime
from rb2.core.store import AguiStore
from rb2.history.retention import RetentionPolicy, purge
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, CONVERSATIONS_BY_UPDATED, CORE, now_utc, to_us
from rb2.serve.app import build_fastapi_app
from rb2.serve.identity import get_principal
from rb2.shares.store import PENDING_SHARES

_STAMP = MemoryStamp(sdk="stub", version="1")
EXCERPT_ID = "excerpt-under-test"
LEAK = "LEAK"
ESCALATION = {
    "type": "interrupt",
    "interrupts": [{"id": "i1", "reason": "escalation", "metadata": {"summary": f"{LEAK} escalation"}}],
}


def _custom(name: str, value: dict) -> dict:
    return {"type": "CUSTOM", "name": name, "value": value, "timestamp": 1, "rawEvent": {"leak": LEAK}}


HOSTAPP_TURN: list[dict] = [
    {"type": "RUN_STARTED", "threadId": "src", "runId": "r1", "parentRunId": "p", "input": {"messages": [LEAK]}},
    _custom(
        "ragbits.user_message",
        {
            "message_id": "u1",
            "content": "why is the sky blue?",
            "attachments": [{"name": f"{LEAK}.pdf", "url": f"/blobs/{LEAK}"}],
            "author_user_id": f"{LEAK}-user",
            "author_name": f"{LEAK} Alice",
        },
    ),
    {"type": "REASONING_START", "messageId": "r-1"},
    {"type": "REASONING_MESSAGE_START", "messageId": "r-1", "role": "assistant"},
    {"type": "REASONING_MESSAGE_CONTENT", "messageId": "r-1", "delta": f"{LEAK} thinking"},
    {"type": "REASONING_MESSAGE_END", "messageId": "r-1"},
    {"type": "REASONING_END", "messageId": "r-1"},
    {"type": "STEP_STARTED", "stepName": f"{LEAK} step"},
    {"type": "TOOL_CALL_START", "toolCallId": "t1", "toolCallName": "search_wiki", "parentMessageId": "a1"},
    {"type": "TOOL_CALL_ARGS", "toolCallId": "t1", "delta": f'{{"q": "{LEAK}"}}'},
    {"type": "TOOL_CALL_END", "toolCallId": "t1"},
    _custom("ragbits.tool_display", {"toolCallId": "t1", "label": "Search the wiki", "detail": LEAK, "failed": True}),
    {"type": "TOOL_CALL_RESULT", "messageId": "tr1", "toolCallId": "t1", "content": f"{LEAK} result", "role": "tool"},
    {"type": "ACTIVITY_SNAPSHOT", "messageId": "p1", "activityType": "PLAN", "content": {"steps": [LEAK]}},
    {"type": "ACTIVITY_SNAPSHOT", "messageId": "s1", "activityType": "SUBAGENTS", "content": {"rows": [LEAK]}},
    {"type": "ACTIVITY_DELTA", "messageId": "s1", "activityType": "SUBAGENTS", "patch": [{"value": LEAK}]},
    _custom("ragbits.warning", {"text": f"{LEAK} warning"}),
    _custom("hostapp.followup_messages", {"messages": [f"{LEAK} ask more"]}),
    _custom("hostapp.reference", {"id": "ref1", "title": LEAK}),
    _custom("ragbits.image", {"url": f"/blobs/{LEAK}"}),
    _custom("ragbits.artifact", {"id": "f1", "name": f"{LEAK}.xlsx", "mimeType": "x", "url": "/blobs/f1"}),
    _custom("ragbits.compaction", {"phase": "done", "summary": f"{LEAK} summary"}),
    _custom("ragbits.usage", {"usage": {"m": {"total_tokens": 9}}}),
    _custom("ragbits.context_usage", {"used_tokens": 1}),
    _custom("hostapp.redaction_summary", {"counts": {"EMAIL": 1}}),
    _custom("hostapp.conversation_summary", {"text": f"{LEAK} summary"}),
    _custom("ragbits.resume_decisions", {"decisions": [LEAK]}),
    _custom("acme.brand_new_event", {"anything": LEAK}),
    {"type": "STATE_SNAPSHOT", "snapshot": {"leak": LEAK}},
    {"type": "STATE_DELTA", "delta": [{"value": LEAK}]},
    {"type": "MESSAGES_SNAPSHOT", "messages": [{"content": LEAK}]},
    {"type": "RAW", "event": LEAK},
    {"type": "TEXT_MESSAGE_START", "messageId": "a1", "role": "assistant", "name": LEAK, "timestamp": 5},
    {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a1", "delta": "Rayleigh scattering.", "rawEvent": {"x": LEAK}},
    {"type": "TEXT_MESSAGE_END", "messageId": "a1"},
    {"type": "RUN_ERROR", "message": "boom " + "x" * 400, "code": "tool_failed"},
    {"type": "RUN_FINISHED", "threadId": "src", "runId": "r1", "result": LEAK, "outcome": ESCALATION},
]

TEXT_ONLY_GOLDEN: list[dict] = [
    {"type": "RUN_STARTED", "threadId": EXCERPT_ID, "runId": "r1"},
    {
        "type": "CUSTOM",
        "name": "ragbits.user_message",
        # The co-author is said to be there, never who: no id, no name.
        "value": {"message_id": "u1", "content": "why is the sky blue?", "author_name": OTHER_AUTHOR},
    },
    {"type": "TEXT_MESSAGE_START", "messageId": "a1", "role": "assistant"},
    {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a1", "delta": "Rayleigh scattering."},
    {"type": "TEXT_MESSAGE_END", "messageId": "a1"},
    {"type": "RUN_ERROR", "message": "The run failed."},
    {"type": "RUN_FINISHED", "threadId": EXCERPT_ID, "runId": "r1", "outcome": {"type": "success"}},
]

TRIAGE_GOLDEN: list[dict] = [
    TEXT_ONLY_GOLDEN[0],
    TEXT_ONLY_GOLDEN[1],
    {"type": "TOOL_CALL_START", "toolCallId": "t1", "toolCallName": "search_wiki"},
    {"type": "TOOL_CALL_END", "toolCallId": "t1"},
    {
        "type": "CUSTOM",
        "name": "ragbits.tool_display",
        "value": {"toolCallId": "t1", "label": "Search the wiki", "failed": True},
    },
    {"type": "TOOL_CALL_RESULT", "messageId": "tr1", "toolCallId": "t1", "role": "tool", "content": ""},
    *TEXT_ONLY_GOLDEN[2:5],
    {"type": "RUN_ERROR", "message": "boom " + "x" * 295, "code": "tool_failed"},
    TEXT_ONLY_GOLDEN[-1],
]


def _rows(events: list[dict], turn_index: int = 0) -> list[dict]:
    return [{"turn_index": turn_index, "run_id": "r1", "created_at": None, "event": event} for event in events]


def _shared(policy: ExcerptPolicy, events: list[dict]) -> list[dict]:
    (turn,) = ExcerptEvents.of(_rows(events), [0], EXCERPT_ID, policy)
    return turn.events


# --- the allowlist ------------------------------------------------------------------------------------


def test_text_only_copies_the_allowlist_and_nothing_else():
    shared = _shared(ExcerptPolicy.text_only(), HOSTAPP_TURN)

    assert shared == TEXT_ONLY_GOLDEN
    assert LEAK not in json.dumps(shared)


def test_only_a_co_authors_turn_is_marked_as_someone_elses():
    # Core names an author only on a turn the owner did not write (ADR 0017), and the chat reads a turn
    # with none as the owner's: the owner's own turn stays unmarked, a co-author's never becomes theirs.
    owners = _custom("ragbits.user_message", {"message_id": "u1", "content": "mine"})
    co_authors = _custom(
        "ragbits.user_message", {"message_id": "u2", "content": "theirs", "author_user_id": "bob", "author_name": "Bob"}
    )

    (own,) = _shared(ExcerptPolicy.text_only(), [owners])
    (other,) = _shared(ExcerptPolicy.text_only(), [co_authors])

    assert own["value"] == {"message_id": "u1", "content": "mine"}
    assert other["value"] == {"message_id": "u2", "content": "theirs", "author_name": OTHER_AUTHOR}


def test_the_errors_and_tool_rows_preset_adds_only_what_triage_needs():
    shared = _shared(ExcerptPolicy.with_errors_and_tool_rows(), HOSTAPP_TURN)

    assert shared == TRIAGE_GOLDEN
    assert LEAK not in json.dumps(shared)


def test_an_event_type_the_policy_never_heard_of_is_dropped_until_it_is_allowed():
    novel = [*HOSTAPP_TURN, {"type": "CUSTOM", "name": "acme.verdict", "value": {"text": "keep", "private": LEAK}}]
    allowed = ExcerptPolicy.text_only().allowing(custom={"acme.verdict": ExcerptRule(keep=("text",))})

    assert _shared(ExcerptPolicy.text_only(), novel) == TEXT_ONLY_GOLDEN
    assert {"type": "CUSTOM", "name": "acme.verdict", "value": {"text": "keep"}} in _shared(allowed, novel)


@pytest.mark.parametrize("event", [{}, {"type": None}, {"type": ["RUN_STARTED"]}, {"type": "CUSTOM", "name": {}}])
def test_a_malformed_event_is_dropped_not_raised(event: dict):
    assert ExcerptPolicy.text_only().copy_event(event, EXCERPT_ID) is None


def test_a_turn_with_nothing_but_its_lifecycle_left_is_not_an_excerpt_turn():
    lifecycle = [event for event in HOSTAPP_TURN if event["type"] in ("RUN_STARTED", "RUN_FINISHED")]

    assert ExcerptEvents.of(_rows(lifecycle), [0], EXCERPT_ID, ExcerptPolicy.text_only()) == []


@pytest.mark.parametrize(
    ("policy", "terminal"),
    [
        (ExcerptPolicy.text_only(), {"type": "RUN_ERROR", "message": "The run failed."}),
        (
            ExcerptPolicy.with_errors_and_tool_rows(),
            {"type": "RUN_ERROR", "message": f"{LEAK} upstream", "code": "agent_error"},
        ),
    ],
)
def test_a_failed_run_still_ends_in_the_excerpt(policy: ExcerptPolicy, terminal: dict):
    # A failed run is logged with RUN_ERROR as its only terminal event: dropping it would leave the
    # replay showing the run as still streaming.
    failed = [
        {"type": "RUN_STARTED", "threadId": "src", "runId": "r1"},
        _custom("ragbits.user_message", {"message_id": "u1", "content": "why?"}),
        {"type": "RUN_ERROR", "message": f"{LEAK} upstream", "code": "agent_error", "rawEvent": LEAK},
    ]

    shared = _shared(policy, failed)

    assert shared[-1] == terminal
    if policy == ExcerptPolicy.text_only():
        assert LEAK not in json.dumps(shared)


def _turn_saying(content: str) -> ExcerptTurn:
    event = {"type": "CUSTOM", "name": "ragbits.user_message", "value": {"message_id": "u1", "content": content}}
    return ExcerptTurn(run_id="r1", created_at=None, events=[event])


@pytest.mark.parametrize(
    ("content", "subject"),
    [
        ("question 2", "question 2"),
        ("  many   words\nacross lines  ", "many words across lines"),
        ("word " * 20, ("word " * 11).strip() + "..."),
        ("日本語のテキスト" * 10, ("日本語のテキスト" * 10)[:57] + "..."),
        ("https://example.com/" + "a" * 80 + " what broke", ("https://example.com/" + "a" * 80)[:57] + "..."),
    ],
)
def test_the_excerpt_subject_is_shortened_without_losing_text_that_has_no_spaces(content: str, subject: str):
    assert ReportExcerptBuilder.subject([_turn_saying(content)]) == subject
    assert len(subject) <= 60


def test_the_excerpt_of_a_turn_that_waited_for_a_confirmation_holds_the_reply():
    asked = _rows(
        [
            {"type": "RUN_STARTED", "threadId": "src", "runId": "r1"},
            _custom("ragbits.user_message", {"message_id": "u1", "content": "create an event"}),
            {"type": "RUN_FINISHED", "threadId": "src", "runId": "r1"},
        ],
        turn_index=0,
    )
    resumed = _rows(
        [
            _custom("ragbits.resume_decisions", {"decisions": []}),
            {"type": "RUN_STARTED", "threadId": "src", "runId": "r2"},
            {"type": "TEXT_MESSAGE_START", "messageId": "a1", "role": "assistant"},
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a1", "delta": "Created."},
            {"type": "TEXT_MESSAGE_END", "messageId": "a1"},
            {"type": "RUN_FINISHED", "threadId": "src", "runId": "r2"},
        ],
        turn_index=1,
    )
    rows = [*asked, *resumed]

    turns = ExcerptEvents.of(rows, TurnSelection.resolve(rows, ["u1"]), EXCERPT_ID, ExcerptPolicy.text_only())

    texts = [event["delta"] for turn in turns for event in turn.events if event["type"] == "TEXT_MESSAGE_CONTENT"]
    assert texts == ["Created."]


# --- the app: share, preview, section, erase, pin -----------------------------------------------------


class TurnsAdapter:
    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        user = ctx.run_input.messages[-1]
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id=f"a-{user.id}", role="assistant")
        yield TextMessageContentEvent(message_id=f"a-{user.id}", delta=f"answer to {user.content}")
        yield TextMessageEndEvent(message_id=f"a-{user.id}")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


@dataclass
class World:
    client: TestClient
    db: object
    tenant: str
    caller: list[Principal] = field(default_factory=list)

    def as_user(self, user_id: str, email: str) -> None:
        self.caller[:] = [Principal(user_id=user_id, tenant_key=self.tenant, email=email, email_verified=True)]

    def turn(self, conversation_id: str, n: int) -> None:
        body = {
            "threadId": conversation_id,
            "runId": f"run-{n}",
            "messages": [{"id": f"u{n}", "role": "user", "content": f"question {n}"}],
            "tools": [],
            "context": [],
            "state": None,
            "forwardedProps": {"agent": "stub"},
        }
        self.client.post("/agui", json=body)

    def report(self, conversation_id: str, message_ids: list[str], **extra) -> dict:
        response = self.client.post(
            "/api/bug-reports",
            json={
                "description": "wrong",
                "conversation_id": conversation_id,
                "include_conversation": True,
                "message_ids": message_ids,
                **extra,
            },
        )
        assert response.status_code == 201
        return response.json()

    def conversations(self) -> dict:
        return self.client.get("/api/conversations").json()

    def log(self, conversation_id: str) -> list[dict]:
        with self.db.read() as view:
            return [row["event"] for _, row in view.prefix(AGUI_EVENTS, self.tenant, conversation_id)]

    def row(self, conversation_id: str) -> dict | None:
        with self.db.read() as view:
            return view.get(CONVERSATIONS, (self.tenant, conversation_id))

    def pending(self, conversation_id: str) -> set[str]:
        with self.db.read() as view:
            return {key[2] for key, _ in view.prefix(PENDING_SHARES, self.tenant, conversation_id)}

    def report_row(self, report_id: int) -> dict:
        with self.db.read() as view:
            return view.get(REPORTS, (self.tenant, report_id))

    def index(self, table) -> list:
        with self.db.read() as view:
            return [key for key, _ in view.prefix(table, self.tenant)]


def build_world(db_conn, tenant, monkeypatch, deliveries) -> World:
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    extensions = discover_extensions()
    extensions["bugreports"] = bugreports(deliveries=deliveries)
    app = build_fastapi_app(adapters={"stub": TurnsAdapter()}, db=db_conn, extensions=extensions)
    world = World(client=None, db=db_conn, tenant=tenant)  # type: ignore[arg-type]
    world.as_user("alice", "alice@acme.com")
    app.dependency_overrides[get_principal] = lambda: world.caller[0]
    with TestClient(app) as client:
        world.client = client
        yield world


@pytest.fixture
def world(db_conn, tenant, monkeypatch):
    yield from build_world(db_conn, tenant, monkeypatch, [ReviewerShare(["qa@acme.com", "dev@acme.com"])])


@pytest.fixture
def conversation(world: World) -> str:
    for n in range(1, 5):
        world.turn("src", n)
    return "src"


def test_a_selection_shares_an_excerpt_of_those_turns_and_none_of_the_source(world: World, conversation: str):
    before = world.log("src")

    filed = world.report("src", ["a-u2", "u3"])

    excerpt_id = filed["shared_conversation_id"]
    assert excerpt_id not in (None, "src")
    assert world.pending(excerpt_id) == {"qa@acme.com", "dev@acme.com"}
    assert world.pending("src") == set()
    texts = [e.get("delta") or (e.get("value") or {}).get("content") for e in world.log(excerpt_id)]
    assert [t for t in texts if t] == [
        "question 2",
        "answer to question 2",
        "question 3",
        "answer to question 3",
    ]
    assert world.log("src") == before
    row = world.row(excerpt_id)
    assert (row["user_id"], row["sdk"], row["agent_id"]) == ("alice", EXCERPT_SDK, EXCERPT_SDK)
    assert row["title"] == "Report excerpt: question 2"
    provenance = row["metadata"][PROVENANCE_KEY]
    assert provenance == {
        "report_id": filed["id"],
        "source_conversation_id": "src",
        "source_user_id": "alice",
        "turns": [1, 2],
    }
    assert world.report_row(filed["id"])["excerpt_conversation_id"] == excerpt_id


def test_the_excerpt_title_never_shows_a_turn_the_filer_did_not_select(world: World, conversation: str):
    assert world.row("src")["title"] == "question 1"

    title = world.row(world.report("src", ["u3"])["shared_conversation_id"])["title"]

    assert title == "Report excerpt: question 3"


def test_a_report_without_a_selection_still_shares_the_whole_conversation(world: World, conversation: str):
    filed = world.report("src", [])

    assert filed["shared_conversation_id"] == "src"
    assert world.pending("src") == {"qa@acme.com", "dev@acme.com"}
    assert world.index(EXCERPTS) == []


def test_two_reports_on_one_source_make_two_excerpts(world: World, conversation: str):
    first = world.report("src", ["u1"])["shared_conversation_id"]
    second = world.report("src", ["u1"])["shared_conversation_id"]

    assert first != second
    assert {key[2] for key in world.index(EXCERPTS)} == {first, second}


def test_a_filer_who_is_the_only_reviewer_gets_no_excerpt(db_conn, tenant, monkeypatch):
    for world in build_world(db_conn, tenant, monkeypatch, [ReviewerShare(["Alice@acme.com"])]):
        world.turn("src", 1)

        filed = world.report("src", ["u1"])

        assert filed["shared_conversation_id"] is None
        assert world.index(EXCERPTS) == []
        assert world.report_row(filed["id"]).get("excerpt_conversation_id") is None
        assert "sections" not in world.conversations()


def test_one_reviewer_share_at_most_since_a_report_is_shared_as_one_excerpt():
    with pytest.raises(ValueError, match="one ReviewerShare"):
        bugreports(deliveries=[ReviewerShare(["qa@acme.com"]), ReviewerShare(["eng@acme.com"])])


def test_a_delivery_listed_before_the_share_still_links_its_excerpt(db_conn, tenant, monkeypatch):
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("postMessage"):
            sent.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    async def token() -> str:
        return "xoxb"

    slack = SlackMessage("#reports", token, conversation_url=_url, transport=httpx.MockTransport(handler))
    for world in build_world(db_conn, tenant, monkeypatch, [slack, ReviewerShare(["qa@acme.com"])]):
        world.turn("src", 1)

        excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]

    assert excerpt_id not in (None, "src")
    assert f"<{_url(excerpt_id)}|View excerpt>" in sent[0]


def test_a_builder_failure_shares_nothing_and_never_falls_back_to_the_conversation(
    world: World, conversation: str, monkeypatch: pytest.MonkeyPatch
):
    async def broken(self, report):
        raise RuntimeError("disk full")

    monkeypatch.setattr(ReportExcerptBuilder, "build", broken)

    filed = world.report("src", ["u1"])

    assert filed["shared_conversation_id"] is None
    assert world.pending("src") == set()
    assert world.index(EXCERPTS) == []
    assert not [key for key in world.index(CONVERSATIONS) if key[1] != "src"]


def test_a_source_erased_while_its_excerpt_is_made_gets_no_excerpt(
    world: World, conversation: str, monkeypatch: pytest.MonkeyPatch
):
    copy_turns = ExcerptEvents.of

    def erased_meanwhile(*args, **kwargs):
        turns = copy_turns(*args, **kwargs)
        # Between the read of the source's log and the excerpt's write: an erase that commits here
        # finds no excerpt to ask about, so one written after it would outlive it.
        with world.db.write_sync(CORE.module_id, replicate=False) as txn:
            row = txn.get(CONVERSATIONS, (world.tenant, "src"))
            txn.put(CONVERSATIONS, (world.tenant, "src"), {**row, "status": "deleted"})
        return turns

    monkeypatch.setattr(ExcerptEvents, "of", staticmethod(erased_meanwhile))

    filed = world.report("src", ["u1"])

    assert filed["shared_conversation_id"] is None
    assert world.index(EXCERPTS) == [] and world.index(EXCERPTS_BY_ID) == []
    assert not [key for key in world.index(CONVERSATIONS) if key[1] != "src"]
    assert world.report_row(filed["id"]).get("excerpt_conversation_id") is None


def test_a_selection_no_saved_turn_holds_is_refused_and_not_filed(world: World, conversation: str):
    # A turn is written when it ends: a message still streaming has ids the log does not hold yet.
    response = world.client.post(
        "/api/bug-reports",
        json={"description": "x", "conversation_id": "src", "include_conversation": True, "message_ids": ["nope"]},
    )

    assert response.status_code == 422
    assert world.index(REPORTS) == []
    assert world.pending("src") == set()
    assert world.index(EXCERPTS) == []


def test_the_excerpt_copies_the_turns_the_route_checked_not_a_turn_saved_since(
    world: World, conversation: str, monkeypatch: pytest.MonkeyPatch
):
    checked = router_module.load_transcript

    async def resumed_meanwhile(*args, **kwargs):
        transcript = await checked(*args, **kwargs)
        # After the route's read and before the excerpt's: a confirmation answered now saves a resumed
        # run, which opens with no user message and so belongs to the selected (last) turn.
        store = AguiStore(world.db, sdk="stub")
        with store.turn(world.tenant, "src", owner_user_id="alice"):
            index = store.next_turn_index(world.tenant, "src")
            store.append_events(
                world.tenant,
                "src",
                index,
                "run-late",
                [
                    {"type": "RUN_STARTED", "threadId": "src", "runId": "run-late"},
                    {"type": "TEXT_MESSAGE_START", "messageId": "late", "role": "assistant"},
                    {"type": "TEXT_MESSAGE_CONTENT", "messageId": "late", "delta": LEAK},
                    {"type": "TEXT_MESSAGE_END", "messageId": "late"},
                    {"type": "RUN_FINISHED", "threadId": "src", "runId": "run-late"},
                ],
            )
        return transcript

    monkeypatch.setattr(router_module, "load_transcript", resumed_meanwhile)

    excerpt_id = world.report("src", ["u4"])["shared_conversation_id"]

    with world.db.read() as view:
        rows = [value for _, value in view.prefix(AGUI_EVENTS, world.tenant, "src")]
    assert TurnSelection.resolve(rows, ["u4"]) == [3, 4]  # resolved again, the selection would take it
    texts = [e.get("delta") or (e.get("value") or {}).get("content") for e in world.log(excerpt_id)]
    assert [t for t in texts if t] == ["question 4", "answer to question 4"]
    assert world.row(excerpt_id)["metadata"][PROVENANCE_KEY]["turns"] == [3]


async def test_a_pinned_turn_gone_from_the_log_makes_no_excerpt(world: World, conversation: str):
    report = dataclasses.replace(_filed(("u1",)), tenant_id=world.tenant, turn_indices=(0, 99))

    with pytest.raises(ExcerptError, match="no longer in the source's log"):
        await ReportExcerptBuilder(world.db).build(report)

    assert world.index(EXCERPTS) == []


def test_an_excerpt_is_purged_no_later_than_its_sources_replay(world: World, conversation: str):
    with world.db.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (world.tenant, "src"))
        txn.delete(CONVERSATIONS_BY_UPDATED, (world.tenant, to_us(row["updated_at"]), "src"))
        row["updated_at"] = now_utc() - timedelta(days=40)
        txn.put(CONVERSATIONS_BY_UPDATED, (world.tenant, to_us(row["updated_at"]), "src"), {})
        txn.put(CONVERSATIONS, (world.tenant, "src"), row)

    excerpt_id = world.report("src", ["u2"])["shared_conversation_id"]

    excerpt = world.row(excerpt_id)
    assert excerpt["updated_at"] == excerpt["created_at"] == world.row("src")["updated_at"]
    purge(world.db, RetentionPolicy(replay_ttl_days=30), tenant_id=world.tenant)
    assert world.log("src") == []
    assert world.log(excerpt_id) == []


def test_a_selection_on_a_conversation_the_filer_does_not_own_is_refused_before_anything_is_made(
    world: World, conversation: str
):
    world.as_user("mallory", "mallory@acme.com")

    response = world.client.post(
        "/api/bug-reports",
        json={"description": "x", "conversation_id": "src", "include_conversation": True, "message_ids": ["u1"]},
    )

    assert response.status_code == 404
    assert world.index(EXCERPTS) == []


def test_the_owner_cannot_continue_an_excerpt(world: World, conversation: str):
    excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]
    before = world.log(excerpt_id)
    rows_before = world.row(excerpt_id)

    response = world.client.post(
        "/agui",
        json={
            "threadId": excerpt_id,
            "runId": "again",
            "messages": [{"id": "u9", "role": "user", "content": "carry on"}],
            "tools": [],
            "context": [],
            "state": None,
            "forwardedProps": {"agent": "stub"},
        },
    )

    assert "read_only" in response.text
    assert world.log(excerpt_id) == before
    assert world.row(excerpt_id)["updated_at"] == rows_before["updated_at"]
    assert "answer to carry on" not in response.text


class ExcerptNamedAdapter(TurnsAdapter):
    sdk = EXCERPT_SDK


def test_an_excerpt_stays_read_only_even_with_an_adapter_under_its_sdk(world: World, conversation: str):
    # Past the boot check (which refuses this registration): the turn refusal alone must hold.
    excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]
    before = world.log(excerpt_id)
    world.client.app.state.runtime.adapters[EXCERPT_SDK] = ExcerptNamedAdapter()

    response = world.client.post(
        "/agui",
        json={
            "threadId": excerpt_id,
            "runId": "again",
            "messages": [{"id": "u9", "role": "user", "content": "carry on"}],
            "tools": [],
            "context": [],
            "state": None,
            "forwardedProps": {"agent": EXCERPT_SDK},
        },
    )

    assert "read_only" in response.text
    assert "answer to carry on" not in response.text
    assert world.log(excerpt_id) == before


def test_the_excerpt_sdk_is_reserved_and_the_name_is_namespaced():
    assert bugreports().reserved_sdks == (EXCERPT_SDK,)
    assert EXCERPT_SDK.startswith("ragbits.")


@pytest.mark.parametrize("key", [EXCERPT_SDK, "innocent"], ids=["by-name", "by-adapter-sdk"])
def test_an_agent_registered_under_the_excerpt_sdk_fails_the_open(db_conn, key: str):
    runtime = AgentRuntime(extensions={"bugreports": bugreports()})

    with pytest.raises(ValueError, match="reserved"):
        runtime.open(db_conn, {"stub": TurnsAdapter(), key: ExcerptNamedAdapter()})

    assert not runtime.is_open


async def test_a_turn_local_adapter_under_the_excerpt_sdk_is_refused(db_conn, tenant):
    runtime = AgentRuntime(db_conn, {"stub": TurnsAdapter()}, extensions={"bugreports": bugreports()})
    run_input = RunAgentInput(
        thread_id="fresh",
        run_id="r1",
        messages=[{"id": "u1", "role": "user", "content": "hi"}],
        tools=[],
        context=[],
        state=None,
        forwarded_props={"agent": EXCERPT_SDK},
    )

    with pytest.raises(ValueError, match="reserved"):
        await runtime.run_turn(
            Principal(user_id="alice", tenant_key=tenant), run_input, channel="web", adapter=ExcerptNamedAdapter()
        )


def test_the_preview_is_what_the_share_writes(world: World, conversation: str):
    preview = world.client.post(
        "/api/bug-reports/excerpt-preview", json={"conversation_id": "src", "message_ids": ["a-u2", "u3"]}
    )
    shared_id = world.report("src", ["a-u2", "u3"])["shared_conversation_id"]
    replay = world.client.get("/api/conversations/replay", params={"conversation_id": shared_id}).json()

    def normalized(turns: list[dict]) -> str:
        return json.dumps(turns).replace(shared_id, "T").replace('"excerpt"', '"T"')

    assert preview.status_code == 200
    assert list(preview.json()) == ["turns"]
    assert [turn["turn_index"] for turn in preview.json()["turns"]] == [0, 1]
    assert normalized(preview.json()["turns"]) == normalized(replay["turns"])


def test_the_preview_is_owner_only_and_writes_nothing(world: World, conversation: str):
    conversations_before = world.index(CONVERSATIONS)
    body = {"conversation_id": "src", "message_ids": ["u1"]}

    assert world.client.post("/api/bug-reports/excerpt-preview", json=body).status_code == 200
    world.as_user("mallory", "mallory@acme.com")
    assert world.client.post("/api/bug-reports/excerpt-preview", json=body).status_code == 404
    assert (
        world.client.post(
            "/api/bug-reports/excerpt-preview", json={"conversation_id": "nope", "message_ids": ["u1"]}
        ).status_code
        == 404
    )

    assert world.index(CONVERSATIONS) == conversations_before
    assert world.index(EXCERPTS) == []


@pytest.mark.parametrize(
    "body",
    [
        {"conversation_id": "src", "message_ids": []},
        {"conversation_id": "src", "message_ids": ["x"] * 101},
        {"conversation_id": "src", "message_ids": ["u1"], "tenant_id": "other"},
    ],
    ids=["empty", "too-many", "unknown-field"],
)
def test_the_preview_rejects_a_malformed_selection(world: World, conversation: str, body: dict):
    assert world.client.post("/api/bug-reports/excerpt-preview", json=body).status_code == 422


def test_the_preview_of_unknown_messages_is_no_turns(world: World, conversation: str):
    response = world.client.post(
        "/api/bug-reports/excerpt-preview", json={"conversation_id": "src", "message_ids": ["nope"]}
    )

    assert response.json() == {"turns": []}


def test_the_preview_is_unavailable_where_nothing_shares_an_excerpt(db_conn, tenant, monkeypatch):
    (plain,) = list(build_world(db_conn, tenant, monkeypatch, []))

    response = plain.client.post(
        "/api/bug-reports/excerpt-preview", json={"conversation_id": "src", "message_ids": ["u1"]}
    )

    assert response.status_code == 404


def test_the_reports_section_holds_the_filers_excerpts_and_the_owned_list_does_not(world: World, conversation: str):
    excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]

    listing = world.conversations()

    assert [row["conversation_id"] for row in listing["conversations"]] == ["src"]
    (section,) = listing["sections"]
    assert section["id"] == "reports"
    assert [row["conversation_id"] for row in section["conversations"]] == [excerpt_id]
    assert section["actions"] == ["delete"]
    assert section["placement"] == "after_shared"
    assert section["collapsible"] is True and section["collapsed"] is True
    assert section["delete_hint"]
    # Core, not the section hook, says it is read-only (a reserved sdk, ADR 0185).
    assert [row["permission"] for row in section["conversations"]] == ["read"]
    assert [row["permission"] for row in listing["conversations"]] == ["write"]


def test_an_excerpt_stays_read_only_for_its_owner_without_the_section_hook(
    world: World, conversation: str, monkeypatch: pytest.MonkeyPatch
):
    # As when an operator switches bugreports off by feature flag: its read hooks stop running, the
    # runtime still refuses every turn, and core still says so.
    excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]

    async def unplaced(self, principal, db, payload):
        return payload

    monkeypatch.setattr(ReportsSectionHooks, "augment_conversation_list", unplaced)

    listed = {row["conversation_id"]: row["permission"] for row in world.conversations()["conversations"]}
    assert listed == {"src": "write", excerpt_id: "read"}
    assert _replay(world, excerpt_id)["permission"] == "read"


def test_there_is_no_reports_section_until_there_is_an_excerpt(world: World, conversation: str):
    assert "sections" not in world.conversations() or world.conversations()["sections"] == []


def test_a_reviewer_finds_the_excerpt_under_shared_with_you_and_never_the_source(world: World, conversation: str):
    excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]
    world.as_user("rev", "qa@acme.com")

    listing = world.conversations()

    assert [row["conversation_id"] for row in listing["conversations"]] == [excerpt_id]
    assert listing["conversations"][0]["owned"] is False
    assert listing["conversations"][0]["permission"] == "read"
    assert listing.get("sections", []) == []
    assert world.client.get("/api/conversations/replay", params={"conversation_id": "src"}).status_code == 404


def test_erasing_the_source_leaves_the_excerpt_and_the_report_keeps_its_reference(world: World, conversation: str):
    filed = world.report("src", ["u1"])
    excerpt_id = filed["shared_conversation_id"]

    assert world.client.delete("/api/conversations", params={"conversation_id": "src"}).status_code == 204

    assert world.row("src")["status"] == "deleted"
    assert world.log(excerpt_id)
    assert world.pending(excerpt_id) == {"qa@acme.com", "dev@acme.com"}
    report = world.report_row(filed["id"])
    assert report["excerpt_conversation_id"] == excerpt_id
    assert (report["conversation_id"], report["message_ids"], report["include_conversation"]) == (None, [], False)


def _replay(world: World, conversation_id: str) -> dict:
    return world.client.get("/api/conversations/replay", params={"conversation_id": conversation_id}).json()


def test_the_owner_opens_their_excerpt_read_only_but_still_owning_it(world: World, conversation: str):
    excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]

    opened = _replay(world, excerpt_id)

    assert (opened["owned"], opened["permission"]) == (True, "read")


def test_a_normal_conversation_stays_writable_for_its_owner(world: World, conversation: str):
    world.report("src", ["u1"])

    opened = _replay(world, "src")

    assert (opened["owned"], opened["permission"]) == (True, "write")


def test_a_reviewers_view_of_the_excerpt_is_untouched(world: World, conversation: str):
    excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]
    world.as_user("rev", "qa@acme.com")
    world.conversations()

    opened = _replay(world, excerpt_id)

    assert (opened["owned"], opened["permission"]) == (False, "read")


def test_the_dependents_hook_names_the_excerpts_of_the_source_and_nobody_elses(world: World, conversation: str):
    world.turn("other", 1)
    excerpt_id = world.report("src", ["u1"])["shared_conversation_id"]
    with world.db.read() as view:
        mine = excerpt_dependents(view, world.tenant, "src")
        others = excerpt_dependents(view, world.tenant, "other")
        of_excerpt = excerpt_dependents(view, world.tenant, excerpt_id)
        elsewhere = excerpt_dependents(view, "another-tenant", "src")

    assert [(d.conversation_id, d.kind) for d in mine] == [(excerpt_id, "report_excerpt")]
    assert mine[0].title == world.row(excerpt_id)["title"]
    assert others == of_excerpt == elsewhere == []
    listed = world.client.get("/api/conversations/dependents", params={"conversation_id": "src"}).json()
    assert [d["conversation_id"] for d in listed["dependents"]] == [excerpt_id]


def test_deleting_with_dependents_erases_source_and_excerpts_together(world: World, conversation: str):
    filed = world.report("src", ["u1"])
    excerpt_id = filed["shared_conversation_id"]
    listed = world.client.get("/api/conversations/dependents", params={"conversation_id": "src"}).json()

    response = world.client.delete(
        "/api/conversations",
        params={"conversation_id": "src", "dependents": "true", "fingerprint": listed["fingerprint"]},
    )

    assert response.status_code == 204
    assert world.row("src")["status"] == "deleted"
    assert world.row(excerpt_id)["status"] == "deleted"
    assert world.log(excerpt_id) == []
    assert world.pending(excerpt_id) == set()
    assert world.index(EXCERPTS) == world.index(EXCERPTS_BY_ID) == []
    assert world.report_row(filed["id"])["excerpt_conversation_id"] is None


def test_deleting_an_excerpt_takes_the_share_back_and_unlinks_the_report(world: World, conversation: str):
    filed = world.report("src", ["u1"])
    excerpt_id = filed["shared_conversation_id"]
    other = world.report("src", ["u2"])["shared_conversation_id"]

    assert world.client.delete("/api/conversations", params={"conversation_id": excerpt_id}).status_code == 204

    assert world.row(excerpt_id)["status"] == "deleted"
    assert world.pending(excerpt_id) == set()
    assert world.report_row(filed["id"])["excerpt_conversation_id"] is None
    assert [key[2] for key in world.index(EXCERPTS)] == [other]
    assert [key[1] for key in world.index(EXCERPTS_BY_ID)] == [other]
    assert world.row("src")["status"] != "deleted"
    assert world.log("src")


# --- what the other deliveries say about an excerpt ---------------------------------------------------


def _filed(message_ids: tuple[str, ...]) -> FiledReport:
    from datetime import datetime, timezone

    return FiledReport(
        tenant_id="t",
        report_id=7,
        kind="bug",
        description="broken",
        conversation_id="src",
        message_id=None,
        include_conversation=True,
        diagnostics=None,
        filer=Principal(user_id="alice", tenant_key="t", email="alice@acme.com", email_verified=True),
        created_at=datetime.now(timezone.utc),
        message_ids=message_ids,
    )


def _url(conversation_id: str) -> str:
    return f"https://app.test/c/{conversation_id}"


def test_the_issue_template_links_the_excerpt_and_never_the_source_for_a_selection():
    prior = [DeliveryResult(extra={"shared_conversation_id": "exc-1"})]
    transcript = object()

    partial = template_draft(_filed(("u1",)), transcript, _url, prior)  # type: ignore[arg-type]
    unshared = template_draft(_filed(("u1",)), transcript, _url, [])  # type: ignore[arg-type]

    assert "https://app.test/c/exc-1" in partial.body and "c/src" not in partial.body
    assert "app.test" not in unshared.body


@pytest.mark.asyncio
async def test_an_apps_own_issue_draft_links_the_excerpt_it_could_not_know():
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content)["body"])
        return httpx.Response(201, json={"number": 1, "html_url": "https://gh/1"})

    async def token() -> str:
        return "ghp"

    async def drafter(report, transcript):
        return IssueDraft(title="Export is broken", body="Drafted by the app's model.")

    issue = GitHubIssue("acme/app", token, draft=drafter, conversation_url=_url, transport=httpx.MockTransport(handler))
    transcript = object()
    await issue(_filed(("u1",)), transcript, prior=[DeliveryResult(extra={"shared_conversation_id": "exc-1"})])  # type: ignore[arg-type]
    await issue(_filed(("u1",)), transcript, prior=[])  # type: ignore[arg-type]

    assert bodies[0] == "Drafted by the app's model.\n\n## Shared conversation\n- https://app.test/c/exc-1"
    assert bodies[1] == "Drafted by the app's model."


@pytest.mark.asyncio
async def test_slack_links_the_excerpt_and_says_it_is_partly_shared():
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("postMessage"):
            sent.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    async def token() -> str:
        return "xoxb"

    slack = SlackMessage("#reports", token, conversation_url=_url, transport=httpx.MockTransport(handler))
    await slack(_filed(("u1", "u2")), None, prior=[DeliveryResult(extra={"shared_conversation_id": "exc-1"})])
    await slack(_filed(("u1", "u2")), None, prior=[])

    assert "<https://app.test/c/exc-1|View excerpt>" in sent[0] and "partly shared: 2" in sent[0]
    assert "app.test" not in sent[1] and "Part of the conversation was shared" in sent[1]


@pytest.mark.parametrize(
    ("hooks", "expected"),
    [(ReportsSectionHooks(), DELETE_HINT), (ReportsSectionHooks("Say this instead."), "Say this instead.")],
)
def test_the_delete_hint_of_the_reports_section_is_the_apps_to_word(hooks: ReportsSectionHooks, expected: str):
    row = {"conversation_id": "x", "owned": True, "sdk": EXCERPT_SDK}

    payload = asyncio.run(hooks.augment_conversation_list(None, None, {"conversations": [row]}))

    assert payload["sections"][0]["delete_hint"] == expected


@pytest.mark.parametrize(("options", "searchable"), [({}, False), ({"reports_searchable": True}, True)])
def test_search_reaches_the_reports_section_only_when_the_app_says_so(options: dict, searchable: bool):
    hooks = bugreports(**options).conversation_reads
    row = {"conversation_id": "x", "owned": True, "sdk": EXCERPT_SDK}

    payload = asyncio.run(hooks.augment_conversation_list(None, None, {"conversations": [row]}))

    assert payload["sections"][0]["searchable"] is searchable
