"""The contract #234 actually asked for, tested clause by clause (ADR 0057).

`test_secret_redaction.py` tests the units — this file tests the *task*. Every section below is one
of the issue's scope items, and each test is written from the requirement rather than from the
implementation, so a refactor that quietly drops a clause fails here.

The issue's clauses, in its order:

A. Name the two interventions separately and record which is pursued — **both**.
B. Source-side prevention: filter what a tool may hand the model, before it reaches the model.
C. Post-hoc redaction of the **event log only** — never the history that is replayed back in,
   because prompt caching keys on a stable prefix.
D. Credentials are the floor; PII is a stretch goal, not a requirement.
E. Fail-open, loud not silent, mirroring the connections store's degraded path.
F. The transform lives on the shared write path, uniform across SDK codecs — never duplicated
   per-adapter.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
from pathlib import Path

import pytest
from rb2.core.redaction import PLACEHOLDER, redact_value
from rb2.core.session_store import RedbSessionStore
from rb2.core.store import AguiStore
from rb2.core.tools import bind, describe_tools
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.replication import install, pending
from rb2.history.stores.pydantic_store import PydanticAIStore
from rb2.history.tables import TURNS

REPO_ROOT = Path(__file__).resolve().parents[1]

# The issue's own motivating example: `cat .env` hands the model a secret whole, when the user's
# actual need (`grep CLAUDE_SECRET .env`) never required the model to see the value at all.
DOT_ENV = "\n".join(
    [
        "APP_NAME=ragbits",
        "LOG_LEVEL=debug",
        "CLAUDE_SECRET=sk-ant-api03-" + "z" * 40,
        "DATABASE_URL=postgres://ragbits:tr0ub4dor-and-3@db.internal:5432/ragbits",
        "TIMEOUT_SECONDS=30",
    ]
)

SECRET_FRAGMENTS = ("sk-ant-api03-", "tr0ub4dor-and-3")


class ShellTools:
    """A tool that returns more than the caller asked for. The issue's `cat .env`."""

    def __init__(self, credential: str) -> None:
        self._credential = credential

    async def cat(self, path: str) -> str:
        """Print a file."""
        return DOT_ENV


def _cat_spec():
    described = next(t for t in describe_tools(ShellTools, "shell") if t.method_name == "cat")
    return bind(described, ShellTools("cred"))


# =====================================================================================
# B. Source-side prevention — the secret never reaches the model at all
# =====================================================================================


def test_the_cat_dotenv_case_hands_the_model_the_file_without_the_secrets():
    """The issue's example, end to end at the tool boundary.

    The point is not "the tool returned less" — it is that the *useful* content survives intact
    while the values do. An agent asked to check `APP_NAME` still can; one asked for the secret is
    told a value was withheld rather than being handed it.
    """
    result = asyncio.run(_cat_spec().handler(path=".env"))

    for fragment in SECRET_FRAGMENTS:
        assert fragment not in result
    # Everything the user legitimately wanted is untouched.
    assert "APP_NAME=ragbits" in result
    assert "LOG_LEVEL=debug" in result
    assert "TIMEOUT_SECONDS=30" in result
    # And the model is told, per key, that something was withheld — not handed a silent hole.
    assert "CLAUDE_SECRET=" in result
    assert PLACEHOLDER.format(name="anthropic-key") in result
    assert PLACEHOLDER.format(name="dsn-password") in result


def test_only_a_tool_this_framework_binds_is_screened():
    """The boundary the screen actually has, pinned so it is a property and not a hopeful reading.

    `bind` is where the screen goes, which is what makes it unavoidable for every connected and
    capability tool on all four SDKs. The cost of putting it there is that a tool ragbits never binds
    is not screened: an agent SDK's own built-in tools, an external MCP server, a tool a Pydantic or
    OpenAI agent attaches itself. On the Claude adapter that is not hypothetical — it runs
    `permission_mode="bypassPermissions"` and leaves the built-in file and shell tools permitted
    whenever `allowed_tools` is empty, so the issue's `cat .env` written with a *built-in* `Read`
    reaches the model whole.

    The event log still redacts it, so the stored copy is clean. This asserts the gap rather than
    hiding it, because the test above is named for `cat .env` and would otherwise read as covering
    a case it does not. Recorded in ADR 0057's consequences and in `concepts/where-next.md`.
    """
    unbound = ShellTools("cred").cat  # what an SDK-native tool amounts to: never through `bind`
    assert asyncio.run(unbound(path=".env")) == DOT_ENV

    # And the log redaction is what stands behind it.
    scrubbed, found = redact_value({"type": "TOOL_CALL_RESULT", "content": DOT_ENV})
    assert "anthropic-key" in found
    for fragment in SECRET_FRAGMENTS:
        assert fragment not in scrubbed["content"]


def test_the_same_case_written_the_binary_way_is_screened_too():
    """`open(path, "rb").read()` is the other obvious way to write the issue's `cat .env`.

    A screen that only understood `str` would have been trivially bypassed by a tool author who
    never thought about it — which is every tool author.
    """

    class BinaryShellTools:
        def __init__(self, credential: str) -> None:
            self._credential = credential

        async def cat_bytes(self, path: str) -> bytes:
            """Print a file, as bytes."""
            return DOT_ENV.encode()

    described = next(t for t in describe_tools(BinaryShellTools, "shell") if t.method_name == "cat_bytes")
    result = asyncio.run(bind(described, BinaryShellTools("cred")).handler(path=".env"))

    assert isinstance(result, bytes)
    decoded = result.decode()
    assert not any(fragment in decoded for fragment in SECRET_FRAGMENTS)
    assert "APP_NAME=ragbits" in decoded


def test_no_agent_sdk_edge_can_reach_an_unscreened_result():
    """Both handler forms, because the four edges do not agree on which one they take.

    Claude's edge deliberately takes `raw_handler` so it can render `is_error` itself; the other
    three take `handler`. A screen applied to only one of them would leak on exactly one SDK, which
    is the per-adapter divergence the issue asked to avoid.
    """
    spec = _cat_spec()
    assert spec.raw_handler is not None
    for handler in (spec.handler, spec.raw_handler):
        result = asyncio.run(handler(path=".env"))
        assert not any(fragment in result for fragment in SECRET_FRAGMENTS)


def test_the_screen_is_applied_where_the_handler_is_bound_not_where_it_is_rendered():
    """Structural: `bind` is the only place core produces a callable spec, so an adapter added
    tomorrow inherits the screen without knowing it exists."""
    source = inspect.getsource(bind)
    assert "screened(" in source
    # Both fields are built from the screened callable, never from the bare attribute.
    assert "raw_handler=bound" in source


def test_the_claude_edge_screens_through_its_own_mcp_wrapper():
    """The highest-risk edge, driven through its real rendering path rather than asserted about.

    Claude wraps each spec as an in-process MCP tool around `raw_handler`. If the screen sat in
    `guarded` alone this test would show the secret in the content block.
    """
    connected_tools = pytest.importorskip("rb2.adapters.claude.connected_tools")

    sdk_tool, _identifier = connected_tools._as_sdk_tool(_cat_spec())
    block = asyncio.run(sdk_tool.handler({"path": ".env"}))
    rendered = json.dumps(block)

    assert not any(fragment in rendered for fragment in SECRET_FRAGMENTS)
    assert "APP_NAME=ragbits" in rendered


# =====================================================================================
# C. Post-hoc redaction of the event log — and NOT of anything replayed into the model
# =====================================================================================

PASTED_SECRET = "ghp_" + "b" * 36
PASTED_EVENT = {
    "type": "TEXT_MESSAGE_CONTENT",
    "messageId": "msg-1",
    "delta": f"deploy with {PASTED_SECRET}",
}


def test_the_event_log_covers_what_the_tool_screen_cannot_reach(db_conn, tenant):
    """A secret pasted straight into the composer was never tool-mediated.

    This is the whole justification for the second, weaker intervention existing at all.
    """
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c-pasted"):
        store.append_events(tenant, "c-pasted", 0, "r-0", [PASTED_EVENT])

    (row,) = store.load_events(tenant, "c-pasted")
    assert PASTED_SECRET not in row["event"]["delta"]


@pytest.mark.parametrize("enabled", ["on", "off"])
def test_replayed_memory_is_byte_identical_whether_or_not_redaction_is_on(tenant, db_conn, monkeypatch, enabled):
    """**The cache guarantee.** The issue's central constraint, stated as an equality.

    Agent memory is replayed into the model on every subsequent turn and prompt caching keys on a
    stable prefix. So the bytes that come back out of the journal must not depend on whether the
    event-log redaction ran — if they ever do, every turn downstream of a rewrite misses cache, and
    that is precisely the cost the issue refused to pay.
    """
    monkeypatch.setenv("RAGBITS_EVENT_LOG_REDACTION", enabled)
    payload = json.dumps([{"role": "user", "content": PASTED_EVENT["delta"]}]).encode()
    conversation = f"c-cache-{enabled}"

    journal = MemoryJournalStore(db_conn)
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, conversation) as txn:
        store.append_events(tenant, conversation, 0, "r-0", [PASTED_EVENT])
        journal.append_entry(tenant, conversation, payload, txn=txn)

    replayed, _seq = journal.materialize(tenant, conversation)
    assert replayed == payload, "redaction must never move the prompt prefix"
    assert PASTED_SECRET in replayed.decode()


def test_the_claude_session_mirror_is_not_redacted_either(tenant, db_conn):
    """Claude's SDK resumes from its own session transcript rather than a replayed list.

    Same rule, different storage shape: it is what the model is rebuilt from, so it is memory, not
    the event log. A redaction reaching it would corrupt an SDK-owned resume payload.
    """
    sessions = RedbSessionStore(db_conn, tenant, "c-session")
    key = {"session_id": "s-1", "project_key": "p-1"}
    entries = [{"role": "user", "content": PASTED_EVENT["delta"]}]

    asyncio.run(sessions.append(key, entries))
    assert asyncio.run(sessions.load(key)) == entries


def test_the_runner_messages_table_is_not_redacted(tenant, db_conn):
    """`messages` is the runners' record and, for Pydantic and OpenAI, is fed straight back into
    the model (`message_history=` / `Runner.run`). It is replayed history, so the same rule that
    exempts the journal exempts it — and no redaction hook is installed on that write path."""
    store = PydanticAIStore(db_conn)
    payload = {"parts": [{"part_kind": "user-prompt", "content": PASTED_EVENT["delta"]}], "kind": "request"}
    with store.turn(tenant, "c-runner"):
        store.append_messages(tenant, "c-runner", 0, [payload])

    (native,) = store.load_native(tenant, "c-runner")
    assert PASTED_SECRET in json.dumps(native)


def test_the_redacted_form_is_what_replicates(tenant, db_conn):
    """One transform, not two kept in step.

    The outbox envelope is built from the rows the turn's transaction wrote, so the aggregate can
    only ever receive what was already redacted. A second transform on the drain would be a second
    thing to forget.
    """
    previous = db_conn.outbox_writer
    install(db_conn)
    try:
        store = AguiStore(db_conn, sdk="pydantic_ai")
        with store.turn(tenant, "c-replicate"):
            store.append_events(tenant, "c-replicate", 0, "r-0", [PASTED_EVENT])
        with db_conn.read() as view:
            queued = pending(view, limit=1000)
    finally:
        db_conn.outbox_writer = previous

    shipped = [env for _id, env in queued if env.get("conversation_id") == "c-replicate"]
    assert shipped, "the turn should have queued an envelope"
    assert PASTED_SECRET not in json.dumps(shipped, default=str)


# =====================================================================================
# D. Credentials are the floor; PII is a named stretch, not a requirement
# =====================================================================================


@pytest.mark.parametrize(
    "sample",
    [
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_" + "c" * 36,
        "xoxb-123456789012-abcdefghijkl",
        "sk_live_" + "D" * 24,
        "sk-ant-api03-" + "e" * 40,
        "AIza" + "f" * 35,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhZGEifQ.gGFkZS1zaWduYXR1cmUtaGVyZQ",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaA==\n-----END OPENSSH PRIVATE KEY-----",
    ],
)
def test_the_credential_floor_holds_wherever_a_credential_appears(sample):
    """The floor is defined by the value, not by where it sits — a tool result, a nested field and
    a pasted message must all reach the same answer."""
    for shape in (sample, [sample], {"note": sample}, {"deep": {"deeper": [sample]}}):
        _scrubbed, found = redact_value(shape)
        assert found, f"{sample[:12]}… survived in {type(shape).__name__}"


@pytest.mark.parametrize(
    "pii",
    [
        "Contact ada@example.com about the invoice.",
        "Call +1 (555) 010-9999 between 9 and 5.",
        "Ada Lovelace, 12 Marylebone Road, London",
    ],
)
def test_pii_is_deliberately_not_detected(pii):
    """Not an oversight — a recorded decision (ADR 0057), so changing it should break a test.

    A screen that is on by default lives or dies on its false-positive rate, and an agent whose job
    is to read a contacts list must not find holes in its own tool results. PII is a named deferred
    stretch in `where-next.md`.
    """
    assert redact_value(pii) == (pii, [])


# =====================================================================================
# E. Fail-open, and loud rather than silent
# =====================================================================================


def _explode(_value):
    raise RuntimeError("detector bug")


def test_a_screening_failure_does_not_block_the_tool_call(monkeypatch, caplog):
    monkeypatch.setattr("rb2.core.tools.redact_value", _explode)
    with caplog.at_level(logging.ERROR):
        result = asyncio.run(_cat_spec().handler(path=".env"))

    assert result == DOT_ENV  # the turn proceeds — degraded, not refused
    assert _was_loud(caplog), "a screening failure must log a traceback, not pass silently"


def test_a_redaction_failure_does_not_block_the_turn_from_committing(tenant, db_conn, monkeypatch, caplog):
    """The issue's exact wording: it must not block the turn, and it must not be silent.

    The turn *row* is what proves the turn committed — asserting only that the events landed would
    pass even if the transaction had been rolled back around them.
    """
    monkeypatch.setattr("rb2.core.store.redact_value", _explode)
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with caplog.at_level(logging.ERROR), store.turn(tenant, "c-degraded"):
        store.append_events(tenant, "c-degraded", 0, "r-0", [PASTED_EVENT])
        store.append_usage(tenant, "c-degraded", 0, "anthropic", "claude", {"total_tokens": 1})

    with db_conn.read() as view:
        assert view.last(TURNS, tenant, "c-degraded") is not None, "the turn must still commit"
    (row,) = store.load_events(tenant, "c-degraded")
    assert row["event"]["delta"] == PASTED_EVENT["delta"]  # fail-open: unredacted, not lost
    assert _was_loud(caplog)


def _was_loud(caplog) -> bool:
    """Loud means an ERROR an operator alerts on — not a warning. No traceback: the detector's
    exception can quote the very content it failed on."""
    return any(record.levelno >= logging.ERROR for record in caplog.records)


# =====================================================================================
# F. One transform on the shared path — never duplicated per-adapter
# =====================================================================================


def test_no_adapter_package_carries_its_own_screening_logic():
    """The issue asked for this explicitly: a hook on the shared write path rather than duplicated
    per-adapter logic. Four adapters that each redact are four chances to diverge — and the file
    that forgets is the one nobody notices."""
    offenders = []
    for adapter_dir in sorted((REPO_ROOT / "adapters").glob("rb2-adapters-*")):
        for source in adapter_dir.rglob("*.py"):
            text = source.read_text(encoding="utf-8")
            if "rb2.core.redaction" in text or "redact_value(" in text or "redact_text(" in text:
                offenders.append(str(source.relative_to(REPO_ROOT)))
    assert offenders == [], f"screening must live in core, not in an adapter: {offenders}"


def test_the_detector_is_reachable_without_any_sdk_installed():
    """Core is the framework-free layer (ADR 0037); a detector that dragged in a dependency would
    put the screen behind an optional install."""
    module = importlib.import_module("rb2.core.redaction")
    imported = {
        node.split(".")[0]
        for line in inspect.getsource(module).splitlines()
        if line.startswith(("import ", "from "))
        for node in [line.split()[1]]
    }
    # Stdlib only. `logging` is on the list for the same reason the rest are — it ships with
    # Python, so it cannot put the screen behind an optional install — not as an exemption.
    assert imported <= {"__future__", "re", "collections", "typing", "logging", "dataclasses"}, imported


# =====================================================================================
# Non-regression: redaction must not break what reads the log
# =====================================================================================


def test_redaction_leaves_every_field_the_fold_reads_untouched(tenant, db_conn):
    """The browser is a pure fold of the event log (ADR 0003). Redaction changes content; if it
    changed structure, replay would break for every conversation that ever held a secret."""
    event = {
        "type": "TOOL_CALL_RESULT",
        "messageId": "msg-7",
        "toolCallId": "call-3",
        "role": "tool",
        "content": f"token {PASTED_SECRET}",
    }
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c-fold"):
        store.append_events(tenant, "c-fold", 0, "r-0", [event])

    (row,) = store.load_events(tenant, "c-fold")
    assert {k: v for k, v in row["event"].items() if k != "content"} == {
        k: v for k, v in event.items() if k != "content"
    }
    assert row["event_type"] if "event_type" in row else True
    assert PASTED_SECRET not in row["event"]["content"]


def test_a_blob_reference_survives_redaction(tenant, db_conn):
    """Blob mentions are swept out of the event payload for erase-time GC. A redaction that ate a
    ref would orphan the blob — it would never be collected, and nothing would report it."""
    from rb2.history.blobs import extract_blob_refs

    event = {"type": "ragbits.artifact", "url": "blob://" + "a" * 64, "note": f"key {PASTED_SECRET}"}
    before = extract_blob_refs(event)
    assert before, "fixture must actually contain a blob ref"

    redacted, found = redact_value(event)
    assert found  # the secret beside it was caught
    assert extract_blob_refs(redacted) == before


def test_a_long_streamed_turn_is_still_redacted(tenant, db_conn):
    """The detector's node bound guards one pathological *shape*, not a turn's volume.

    A long streamed answer is one delta event per token chunk, so redacting the turn's list in a
    single walk blew that bound at a few thousand events — and every event in the turn, including
    the one holding the secret, was then persisted unredacted. Per-event walking keeps the bound
    doing its job and keeps a failure local, which is the degraded-path convention #234 named:
    fail the one thing, never the whole endpoint.
    """
    events = [{"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "tok"} for _ in range(13_000)]
    events[0] = {**events[0], "delta": f"deploy with {PASTED_SECRET}"}

    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c-long"):
        store.append_events(tenant, "c-long", 0, "r-0", events)

    rows = store.load_events(tenant, "c-long")
    assert len(rows) == 13_000  # nothing dropped
    assert PASTED_SECRET not in rows[0]["event"]["delta"]


def test_one_unscannable_event_does_not_cost_the_rest_of_the_turn(tenant, db_conn, caplog):
    """Fail-open, but locally. The whole point of the connections-store pattern the issue cites."""
    real = redact_value

    def _boom_on_the_first(value):
        if value == PASTED_EVENT["delta"] or (isinstance(value, dict) and value.get("messageId") == "msg-1"):
            raise RuntimeError("detector bug")
        return real(value)

    import rb2.core.store as store_module

    store = AguiStore(db_conn, sdk="pydantic_ai")
    events = [PASTED_EVENT, {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m2", "delta": f"and {PASTED_SECRET}"}]
    with caplog.at_level(logging.ERROR):
        original = store_module.redact_value
        store_module.redact_value = _boom_on_the_first
        try:
            with store.turn(tenant, "c-partial"):
                store.append_events(tenant, "c-partial", 0, "r-0", events)
        finally:
            store_module.redact_value = original

    first, second = store.load_events(tenant, "c-partial")
    assert PASTED_SECRET in first["event"]["delta"]  # the one that failed rode through
    assert PASTED_SECRET not in second["event"]["delta"]  # the rest were still screened
    assert _was_loud(caplog)
