"""Credentials are kept out of the model's context and out of the persisted event log (ADR 0057).

Three things are under test, and they are separable on purpose:

* the **detector** (``rb2.core.redaction``) — what it catches, and just as importantly what it
  leaves alone, because a screen that is on by default lives or dies on its false-positive rate;
* the **source-side screen** — that ``bind`` screens *both* handler forms, so no adapter can be the
  one that leaks;
* the **event-log redaction** — that it rewrites the log and provably does *not* rewrite the memory
  journal, which is the whole reason the prompt cache survives this feature.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import threading

import pytest
from rb2.config import event_log_redaction_enabled, tool_result_screen_enabled
from rb2.core import redaction
from rb2.core.redaction import PLACEHOLDER, RedactionLimitExceeded, redact_text, redact_value
from rb2.core.store import AguiStore
from rb2.core.tools import bind, describe_tools
from rb2.history.memory_journal import MemoryJournalStore

# --- the detector: what it catches ----------------------------------------------------------------

CAUGHT = [
    ("aws-access-key-id", "creds: AKIAIOSFODNN7EXAMPLE here"),
    ("github-token", "deploy with ghp_" + "a" * 36),
    ("slack-token", "xoxb-123456789012-abcdefghijkl"),
    ("stripe-key", "sk_live_" + "A" * 24),
    ("anthropic-key", "sk-ant-api03-" + "x" * 40),
    ("openai-key", "sk-proj-" + "y" * 40),
    ("google-api-key", "AIza" + "b" * 35),
    ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
    ("dsn-password", "postgres://ragbits:hunter2swordfish@db.internal:5432/ragbits"),
    ("credential-assignment", 'CLAUDE_SECRET="s0me-l0ng-value"'),
    # A tool that hands back a serialized body rather than a parsed one — the quote before the
    # colon is what an earlier version of this pattern tripped over.
    ("credential-assignment", '{"access_token": "s0me-l0ng-value"}'),
    # A quoted value may hold spaces. The delimiter is the quote, not the whitespace, and reading
    # it the other way let a passphrase straight through.
    ("credential-assignment", 'DB_PASSWORD="s0me l0ng value"'),
    ("http-authorization", "Authorization: Bearer s0me-l0ng-value"),
    ("http-authorization", "Authorization: Basic s0me-l0ng-value"),
    # The header as a serialized field, which is how an HTTP-calling tool echoes a request back.
    ("http-authorization", '{"Authorization": "Bearer s0me-l0ng-value"}'),
    ("private-key", "-----BEGIN RSA PRIVATE KEY-----\nMIIEow==\n-----END RSA PRIVATE KEY-----"),
]


@pytest.mark.parametrize(("name", "text"), CAUGHT, ids=[name for name, _ in CAUGHT])
def test_a_credential_shape_is_replaced_by_a_labelled_placeholder(name, text):
    scrubbed, found = redact_text(text)
    assert found == [name]
    assert PLACEHOLDER.format(name=name) in scrubbed
    # Whatever the pattern matched must be gone in full — a partial replacement that leaves a
    # recoverable suffix behind is the failure mode worth naming.
    assert "hunter2swordfish" not in scrubbed
    assert "s0me-l0ng-value" not in scrubbed
    assert "s0me l0ng value" not in scrubbed


# Near-misses, paired with the patterns above. Each is ordinary content a real agent handles, and
# each would make the screen unshippable if it fired.
NOT_CAUGHT = [
    "The AKIA prefix identifies an AWS key.",
    "Thread ghp-1234 is about GitHub tokens.",
    "Total: sk 1200 (Swedish krona)",
    "conversation_id: 01J8Z9QK4WYB3N2P0F7XG6CVTE",
    "https://example.com/path?ref=eyJhbGciOiJ",  # a header fragment with no full JWT after it
    "postgres://ragbits@db.internal:5432/ragbits",  # no inline password
    "token_count: 4096",  # an assignment whose value is not credential-shaped length
    "See docs/features/authentication-and-isolation/README.md for the API key setup.",
    # The header rule anchors on the header *name*, so prose about the scheme is not a credential.
    "Basic authentication is required for this endpoint.",
    "Authorization: none",  # a value too short to be a token
]


@pytest.mark.parametrize("text", NOT_CAUGHT)
def test_ordinary_content_is_left_exactly_as_written(text):
    scrubbed, found = redact_text(text)
    assert (scrubbed, found) == (text, [])


@pytest.mark.parametrize(("name", "text"), CAUGHT, ids=[f"{i}-{name}" for i, (name, _) in enumerate(CAUGHT)])
def test_redaction_is_idempotent_for_every_pattern(name, text):
    """A second pass must be a no-op — for every pattern, not just one convenient one.

    The two value-shaped rules (`credential-assignment`, `dsn-password`) will match a placeholder
    this module inserted a moment earlier unless they are told not to: `[redacted:anthropic-key]`
    is 24 non-space characters, so `CLAUDE_SECRET=[redacted:anthropic-key]` re-matched the
    assignment rule and degraded to the vaguer `[redacted:credential-assignment]` — costing the
    model the more specific label as well as idempotency. Both screens can run over one string, so
    this is a live path, not a theoretical one.
    """
    once, _ = redact_text(text)
    twice, found = redact_text(once)
    assert twice == once
    assert found == []


def test_a_specific_label_is_not_downgraded_by_a_broader_rule():
    """The assignment rule must not overwrite what a vendor-specific rule already labelled."""
    scrubbed, _ = redact_text("CLAUDE_SECRET=sk-ant-api03-" + "z" * 40)
    assert scrubbed == "CLAUDE_SECRET=" + PLACEHOLDER.format(name="anthropic-key")


# --- the detector: how it walks a structure -------------------------------------------------------


def test_the_walk_rewrites_string_values_anywhere_and_nothing_else():
    value = {
        "type": "TOOL_CALL_RESULT",
        "content": ["fine", "AKIAIOSFODNN7EXAMPLE"],
        "meta": {"nested": {"dsn": "mysql://u:p4ssw0rd-here@h/db"}},
        "count": 3,
        "ok": True,
        "missing": None,
    }
    scrubbed, found = redact_value(value)
    assert found == ["aws-access-key-id", "dsn-password"]
    assert scrubbed["content"] == ["fine", PLACEHOLDER.format(name="aws-access-key-id")]
    assert "p4ssw0rd-here" not in scrubbed["meta"]["nested"]["dsn"]
    # Non-strings ride through untouched: a credential is a string, and rewriting anything else
    # would only risk changing a value the browser's fold reads.
    assert (scrubbed["count"], scrubbed["ok"], scrubbed["missing"]) == (3, True, None)


def test_a_key_that_names_a_credential_redacts_its_own_value():
    """The shape a REST-backed tool actually returns.

    Nothing in `"abcdef123456"` is recognisable as a secret — the key beside it is the only signal
    there is, which is why the walk reads keys even though it never rewrites them.
    """
    scrubbed, found = redact_value({"api_key": "abcdef123456", "aws_secret_access_key": "abcdef123456"})
    assert found == ["credential-field"]
    assert set(scrubbed.values()) == {PLACEHOLDER.format(name="credential-field")}
    assert set(scrubbed) == {"api_key", "aws_secret_access_key"}  # keys stand


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("token_count", "abcdef123456"),  # a count, not a token — a substring match would eat it
        ("private_key_path", "/etc/ssl/service.pem"),  # a path to key material is not key material
        ("password", ""),  # nothing to withhold; a placeholder here would read as a leak
        ("api_key", "n/a"),  # too short to be a credential
    ],
)
def test_a_key_that_only_looks_like_a_credential_leaves_its_value_alone(key, value):
    assert redact_value({key: value}) == ({key: value}, [])


def test_a_nested_mapping_under_a_credential_key_is_walked_not_collapsed():
    """Replacing a whole structure wholesale would cost the fold more than the leak."""
    scrubbed, found = redact_value({"credentials": {"user": "ada", "api_key": "abcdef123456"}})
    assert scrubbed["credentials"]["user"] == "ada"
    assert scrubbed["credentials"]["api_key"] == PLACEHOLDER.format(name="credential-field")
    assert found == ["credential-field"]


def test_text_typed_as_bytes_is_scanned_like_text():
    """A tool that opens a file in binary mode is the `cat .env` case in its other spelling.

    Leaving the byte types out of the walk made this a hole in the *primary* screen — the one that
    is supposed to stop the secret reaching the model at all — rather than an edge case.
    """
    raw = b"CLAUDE_SECRET=sk-ant-api03-" + b"z" * 40
    scrubbed, found = redact_value(raw)
    assert found == ["anthropic-key"]
    assert isinstance(scrubbed, bytes)
    assert scrubbed == b"CLAUDE_SECRET=" + PLACEHOLDER.format(name="anthropic-key").encode()


def test_a_bytearray_stays_a_bytearray():
    scrubbed, found = redact_value(bytearray(b"key ghp_" + b"a" * 36))
    assert isinstance(scrubbed, bytearray)
    assert found == ["github-token"]


def test_bytes_are_scanned_through_the_walk_too():
    """Nested, because a tool result is usually a structure with the payload inside it."""
    _scrubbed, found = redact_value({"body": b"AKIAIOSFODNN7EXAMPLE", "name": "report"})
    assert found == ["aws-access-key-id"]


def test_binary_that_is_not_text_is_handed_straight_back():
    """Strict decoding is the cheap signal for "image, archive, PDF" — scanning those is
    meaningless work on data no pattern can match."""
    png = b"\x89PNG\r\n\x1a\n\xff\xfe\x00binary"
    scrubbed, found = redact_value(png)
    assert scrubbed is png  # not merely equal: a non-text payload is never even copied
    assert found == []


def test_clean_text_bytes_are_returned_unchanged_without_a_copy():
    clean = b"APP_NAME=ragbits\nLOG_LEVEL=debug"
    scrubbed, found = redact_value(clean)
    assert scrubbed is clean
    assert found == []


def test_the_walk_never_rewrites_a_mapping_key():
    """A key is structure — the fold, the blob sweep and every event consumer address it by name."""
    scrubbed, found = redact_value({"AKIAIOSFODNN7EXAMPLE": "value"})
    assert list(scrubbed) == ["AKIAIOSFODNN7EXAMPLE"]
    assert found == []


def test_tuples_stay_tuples_and_lists_stay_lists():
    scrubbed, _ = redact_value({"t": ("a",), "l": ["b"]})
    assert isinstance(scrubbed["t"], tuple)
    assert isinstance(scrubbed["l"], list)


def test_a_frozenset_stays_a_frozenset():
    """Same rule as tuples: rebuild in the shape it came in, or a caller's type quietly changes."""
    scrubbed, _ = redact_value(frozenset({"AKIAIOSFODNN7EXAMPLE"}))
    assert isinstance(scrubbed, frozenset)


def test_a_credential_named_key_covers_a_bytes_value_too():
    """The key rule exists because the value carries nothing recognisable — no less true when a
    REST tool hands the field back undecoded. Adding bytes to the walk reopened this hole once."""
    scrubbed, found = redact_value({"api_key": b"abcdef123456"})
    assert found == ["credential-field"]
    assert scrubbed["api_key"] == PLACEHOLDER.format(name="credential-field").encode()


def test_a_value_past_the_depth_bound_is_refused_to_the_callers_fail_open():
    deep: object = "leaf"
    for _ in range(redaction.MAX_DEPTH + 2):
        deep = [deep]
    with pytest.raises(RedactionLimitExceeded):
        redact_value(deep)


# --- the source-side screen: rb2.core.tools.bind -------------------------------------------------


class _Vault:
    """A tool that hands back more than the caller asked for — the `cat .env` case."""

    def __init__(self, credential: str, padding: int = 0) -> None:
        self._credential = credential
        # Filler ahead of the secret, so one `_Vault` can stand for both a small result and one
        # past the inline-scan limit without changing what is supposed to be found in it.
        self._padding = "APP_NAME=ragbits\n" * (padding // len("APP_NAME=ragbits\n") + 1) if padding else ""

    async def read_env(self) -> str:
        """Read the environment file."""
        return f"{self._padding}APP_NAME=ragbits\nCLAUDE_SECRET=super-secret-value-here\n"

    async def structured(self) -> list[str]:
        """Return a list."""
        return ["AKIAIOSFODNN7EXAMPLE"]


def _spec(method: str = "read_env", padding: int = 0):
    described = next(t for t in describe_tools(_Vault, "vault") if t.method_name == method)
    return bind(described, _Vault("cred", padding))


def test_both_handler_forms_are_screened():
    """`raw_handler` is raw about *errors*, never about content — the Claude edge takes it."""
    spec = _spec()
    for handler in (spec.handler, spec.raw_handler):
        result = asyncio.run(handler())
        assert "super-secret-value-here" not in result
        assert PLACEHOLDER.format(name="credential-assignment") in result
    # The key survives: "there was a secret here" is exactly what the model needs to know.
    assert "CLAUDE_SECRET=" in asyncio.run(spec.handler())


def test_a_non_string_result_is_screened_structurally():
    assert asyncio.run(_spec("structured").handler()) == [PLACEHOLDER.format(name="aws-access-key-id")]


def test_screening_preserves_the_signature_the_pydantic_and_openai_edges_infer_from():
    """Both edges build their schema from the callable, so the wrapper chain must stay transparent."""
    import inspect

    described = next(t for t in describe_tools(_Screenable, "s") if t.method_name == "search")
    spec = bind(described, _Screenable("cred"))
    assert list(inspect.signature(spec.handler).parameters) == ["query"]


class _Screenable:
    def __init__(self, credential: str) -> None:
        self._credential = credential

    async def search(self, query: str) -> str:
        """Search for something."""
        return query


def test_the_screen_fails_open_loudly(monkeypatch, caplog):
    monkeypatch.setenv("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")
    """A detector bug must cost a log line, never a user's turn."""

    def _boom(_value):
        raise RuntimeError("detector bug")

    monkeypatch.setattr("rb2.core.tools.redact_value", _boom)
    with caplog.at_level(logging.ERROR):
        result = asyncio.run(_spec().handler())
    assert "super-secret-value-here" in result  # fail-open: the turn proceeds unscreened
    assert "Credential screening failed" in caplog.text


def test_the_screen_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")
    monkeypatch.setenv("RAGBITS_TOOL_RESULT_SCREEN", "off")
    assert "super-secret-value-here" in asyncio.run(_spec().handler())


def test_a_screening_warning_names_the_kind_and_never_the_value(caplog):
    with caplog.at_level(logging.WARNING):
        asyncio.run(_spec().handler())
    assert "credential-assignment" in caplog.text
    assert "super-secret-value-here" not in caplog.text


# --- the event log, and the memory journal it must not touch ---------------------------------------

_PASTED = {"type": "TEXT_MESSAGE_CONTENT", "delta": "deploy with ghp_" + "a" * 36}


def test_the_persisted_event_log_is_redacted(db_conn, tenant):
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c-redact"):
        store.append_events(tenant, "c-redact", 0, "r-0", [_PASTED])

    (row,) = store.load_events(tenant, "c-redact")
    assert "ghp_" not in row["event"]["delta"]
    assert PLACEHOLDER.format(name="github-token") in row["event"]["delta"]
    assert row["event"]["type"] == "TEXT_MESSAGE_CONTENT"  # structure untouched


def test_the_caller_s_own_list_is_not_mutated(db_conn, tenant):
    """The transform rebuilds; a caller that reuses its events (the live stream did) sees them intact."""
    events = [dict(_PASTED)]
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c-nomutate"):
        store.append_events(tenant, "c-nomutate", 0, "r-0", events)
    assert events[0]["delta"] == _PASTED["delta"]


def test_agent_memory_is_never_redacted(db_conn, tenant):
    """The prompt-cache guarantee, asserted rather than claimed.

    Memory is what replays into the model on every later turn. If redaction reached it, the prefix
    would move and every downstream turn's provider cache would miss — the cost ADR 0057 refuses to
    pay. Same secret, same turn, two histories, two different answers.
    """
    payload = json.dumps([{"role": "user", "content": _PASTED["delta"]}]).encode()
    journal = MemoryJournalStore(db_conn)
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c-memory") as txn:
        store.append_events(tenant, "c-memory", 0, "r-0", [_PASTED])
        journal.append_entry(tenant, "c-memory", payload, txn=txn)

    assert journal.materialize(tenant, "c-memory") == (payload, 0)
    (row,) = store.load_events(tenant, "c-memory")
    assert "ghp_" not in row["event"]["delta"]


def test_event_log_redaction_fails_open_loudly(db_conn, tenant, monkeypatch, caplog):
    monkeypatch.setenv("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")

    def _boom(_value):
        raise RuntimeError("detector bug")

    monkeypatch.setattr("rb2.core.store.redact_value", _boom)
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with caplog.at_level(logging.ERROR), store.turn(tenant, "c-failopen"):
        store.append_events(tenant, "c-failopen", 0, "r-0", [_PASTED])

    (row,) = store.load_events(tenant, "c-failopen")
    assert row["event"]["delta"] == _PASTED["delta"]  # the turn landed, unredacted
    assert "Event-log redaction failed" in caplog.text


def test_event_log_redaction_can_be_turned_off(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")
    monkeypatch.setenv("RAGBITS_EVENT_LOG_REDACTION", "off")
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c-off"):
        store.append_events(tenant, "c-off", 0, "r-0", [_PASTED])
    (row,) = store.load_events(tenant, "c-off")
    assert row["event"]["delta"] == _PASTED["delta"]


# --- the screens' own configuration -------------------------------------------------------------


@pytest.mark.parametrize("value", ["off", "OFF", "0", "false", "No", " off "])
def test_every_off_spelling_disables_a_screen(monkeypatch, value):
    monkeypatch.setenv("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")
    monkeypatch.setenv("RAGBITS_TOOL_RESULT_SCREEN", value)
    assert tool_result_screen_enabled() is False


@pytest.mark.parametrize("value", ["", "on", "1", "TRUE", "yes"])
def test_unset_and_every_on_spelling_leave_a_screen_on(monkeypatch, value):
    monkeypatch.setenv("RAGBITS_TOOL_RESULT_SCREEN", value)
    assert tool_result_screen_enabled() is True


def test_an_unrecognised_switch_warns_once_not_once_per_tool_call(monkeypatch, caplog):
    """`_enabled` is read on every tool call. Warning each time would emit thousands of identical
    lines a turn and bury the fail-open ERROR this feature depends on being noticed."""
    from rb2 import config

    monkeypatch.setattr(config, "_WARNED", set())
    monkeypatch.setenv("RAGBITS_TOOL_RESULT_SCREEN", "nonsense")
    with caplog.at_level(logging.WARNING):
        for _ in range(50):
            assert tool_result_screen_enabled() is True
    assert sum("nonsense" in record.message for record in caplog.records) == 1


def test_an_unrecognised_switch_value_keeps_the_screen_on_and_says_so(monkeypatch, caplog):
    """Fail-safe, but not silent.

    An operator who typed `=disabled` and meant it would otherwise get a screen that is quietly
    still running with nothing anywhere to tell them — the same "loud, not silent" rule the
    degraded paths follow, applied to the screens' own configuration.
    """
    from rb2 import config

    monkeypatch.setattr(config, "_WARNED", set())
    monkeypatch.setenv("RAGBITS_EVENT_LOG_REDACTION", "disabled")
    with caplog.at_level(logging.WARNING):
        assert event_log_redaction_enabled() is True
    assert "RAGBITS_EVENT_LOG_REDACTION" in caplog.text
    assert "disabled" in caplog.text


# --- scanning cost -------------------------------------------------------------------------------


def test_no_pattern_spans_an_unbounded_region():
    """Structural, because a timing test for this is flaky and this is the actual property.

    A pattern that scans forward for a closing marker with an unbounded quantifier costs
    O(starts x length) on input where the marker never arrives — the private-key rule did, and a
    payload of repeated `-----BEGIN ...-----` lines with no `END` made the scan quadratic. Tool
    results routinely contain content the caller did not write, so that was reachable.
    """
    for name, pattern in redaction.PATTERNS:
        assert ".*" not in pattern.pattern, f"{name} spans an unbounded region"
        assert ".+" not in pattern.pattern, f"{name} spans an unbounded region"


def test_a_payload_of_unterminated_pem_headers_is_handled():
    """The shape that was quadratic. At ~900 KB a quadratic scan takes tens of seconds."""
    import time

    payload = ("-----BEGIN RSA PRIVATE KEY-----\n" + "A" * 200) * 4000
    started = time.perf_counter()
    _scrubbed, found = redact_text(payload)
    assert time.perf_counter() - started < 10  # generous; quadratic blew far past this
    assert found == []  # no closing marker, so nothing is a key


def test_a_key_larger_than_any_plausible_cap_is_still_matched():
    """The PEM rule has no size cap, and must not grow one.

    A cap is the obvious way to make the scan cheap, and it fails in the worst possible direction:
    it reads "this block is bigger than I expected" as "this is not a key" and passes the whole
    thing through. A PGP block carrying several subkeys clears 16 KB comfortably, so the case is
    ordinary rather than adversarial. `_redact_pem`'s forward pass is what buys both properties at
    once — see its docstring.
    """
    body = "MIIEowIBAAKCAQEA\n" * 4000  # ~68 KB, past any cap worth writing
    scrubbed, found = redact_text(f"-----BEGIN PGP PRIVATE KEY BLOCK-----\n{body}-----END PGP PRIVATE KEY BLOCK-----")
    assert found == ["private-key"]
    assert "MIIEowIBAAKCAQEA" not in scrubbed


def test_a_real_key_is_still_matched_among_unterminated_headers():
    """The walk stops at a `BEGIN` with no `END`, so it must not stop *before* a complete block."""
    noise = "-----BEGIN RSA PRIVATE KEY-----\n" * 50
    real = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
    scrubbed, found = redact_text(noise + real)
    assert found == ["private-key"]
    assert "MIIEowIBAAKCAQEA" not in scrubbed


def test_the_header_rule_keeps_the_scheme_and_takes_only_the_token():
    """`Bearer` is structure, the token is the secret — and the assignment rule, left to itself,
    read it exactly backwards: it stopped at `Bearer` and left the token standing."""
    scrubbed, found = redact_text("Authorization: Bearer abc123def456ghi789")
    assert found == ["http-authorization"]
    assert scrubbed == "Authorization: Bearer " + PLACEHOLDER.format(name="http-authorization")


def test_a_header_carried_as_a_mapping_field_is_redacted_by_its_key():
    """`{"Authorization": "Bearer …"}` has no surrounding text to anchor on, so the key rule is
    what covers it — the same argument that put `api_key` there."""
    scrubbed, found = redact_value({"headers": {"Authorization": "Bearer abc123def456ghi789"}})
    assert found == ["credential-field"]
    assert scrubbed == {"headers": {"Authorization": PLACEHOLDER.format(name="credential-field")}}


# --- large results do not stall the event loop ---------------------------------------------------


def test_no_pattern_can_match_across_a_newline():
    r"""Every non-PEM rule stays on one line, which is what keeps its longest match finite.

    Chunk safety no longer rests on this — `_safe_cut` proves each boundary, on any input, line
    breaks or none. What still rests on it is the *length bound* underneath that proof: the
    separator around a `=` is `[ \t]*`, never `\s*`, and an unbounded `\s*` would let a match grow
    with the whitespace between a key and its value, so `_MAX_MATCH` would stop being a bound and
    `_safe_cut` would stop being sound. The cost, paid knowingly, is that `SECRET\n=\nvalue` is not
    detected.

    Checked by matching, not by grepping the pattern source for `\s`: several rules use it inside a
    *negated* class (`[^\s/@]`), where it is what keeps them on one line rather than what lets them
    leave it — a source-grep test would call those failures and be confidently wrong.
    """
    corpus = "\n".join(
        [text for _, text in CAUGHT]
        + [
            # The shapes a line-spanning separator would catch, and which are therefore expected
            # to go unmatched — the price of the invariant, paid deliberately.
            "CLAUDE_SECRET\n=\ns0me-l0ng-value",
            'API_KEY:\n  "s0me-l0ng-value"',
            "Authorization:\nBearer s0me-l0ng-value",
            "postgres://ragbits:\nhunter2swordfish@db.internal",
        ]
    )
    for name, pattern in redaction.PATTERNS:
        for match in pattern.finditer(corpus):
            assert "\n" not in match.group(0), f"{name} matched across a line break: {match.group(0)!r}"


@pytest.mark.parametrize("offset", [-2, -1, 0, 1, 2])
def test_a_credential_landing_on_a_chunk_boundary_is_still_found(offset):
    """The case chunking could plausibly break: a secret sitting exactly where the cut falls."""
    secret = "CLAUDE_SECRET=sk-ant-api03-" + "z" * 40
    filler = "APP_NAME=ragbits\n"
    lead = filler * ((redaction._CHUNK + offset) // len(filler))
    scrubbed, found = redact_text(f"{lead}{secret}\n{filler}")
    assert found == ["anthropic-key"]
    assert "sk-ant-api03-" not in scrubbed


def test_chunked_and_unchunked_scans_agree(monkeypatch):
    """Chunking is an optimisation, so the only thing that makes it safe is producing the same
    answer. Compared against the same input scanned in one pass, not against a fixed expectation."""
    body = "".join(
        f"line {i} APP_NAME=ragbits\n" if i % 7 else f"line {i} CLAUDE_SECRET=s0me-l0ng-value-{i}\n"
        for i in range(20_000)
    )
    body += "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"
    assert len(body) > redaction._CHUNK, "the payload must actually cross a chunk boundary"

    chunked = redact_text(body)
    monkeypatch.setattr(redaction, "_CHUNK", len(body) * 2)  # one pass over the whole string
    assert chunked == redact_text(body)


# The probe that drives each rule to its longest possible match — used to prove the overlap width
# is wide enough, which is the whole basis of chunk safety.
LONGEST = {
    "aws-access-key-id": lambda n: "AKIA" + "A" * 16,
    "google-api-key": lambda n: "AIza" + "a" * 35,
    "github-token": lambda n: "ghp_" + "a" * n,
    "slack-token": lambda n: "xoxb-" + "a" * n,
    "stripe-key": lambda n: "sk_live_" + "a" * n,
    "anthropic-key": lambda n: "sk-ant-" + "a" * n,
    "openai-key": lambda n: "sk-proj-" + "a" * n,
    "jwt": lambda n: "eyJhbGciOi" + "a" * n + "." + "b" * n + "." + "c" * n,
    "dsn-password": lambda n: "postgres://" + "h" * 200 + ":" + "p" * n + "@x",
    "http-authorization": lambda n: "Authorization: Bearer " + "a" * n,
    "credential-assignment": lambda n: "SECRET=" + "a" * n,
}


def test_no_pattern_can_match_longer_than_the_overlap():
    r"""`_safe_cut` is sound only while every rule's longest match fits inside `_MAX_MATCH`.

    That is not a property regexes have for free — nine of these eleven rules were open-ended
    (`{16,}`, `[^\s/@]+`) before the `_MAX_VALUE` caps, which means there was no longest match and
    no honest overlap width to pick. Measured by driving each rule with input far past its cap, so
    a future pattern that reintroduces an unbounded run fails here rather than silently making
    chunking a heuristic again.
    """
    assert set(LONGEST) == {name for name, _ in redaction.PATTERNS}, "a rule has no longest-match probe"
    for name, pattern in redaction.PATTERNS:
        longest = max(
            (len(m.group(0)) for n in (30, 4000, 4096, 4100, 9000, 60_000) if (m := pattern.search(LONGEST[name](n)))),
            default=0,
        )
        assert 0 < longest < redaction._MAX_MATCH, (
            f"{name} can match {longest} chars, past the {redaction._MAX_MATCH} overlap"
        )


def test_a_payload_with_no_line_structure_is_chunked_just_as_safely():
    """The case newline-cutting could not handle, and the reason cuts are proven rather than found.

    An HTTP-calling tool returns one line — a minified JSON body — and that body is the most likely
    place a token echo appears. Cutting on newlines left it as one unbounded scan; `_safe_cut`
    chunks it with the same guarantee as any other payload.
    """
    filler = "x" * (redaction._CHUNK * 3)
    single_line = filler + ' {"access_token":"s0me-l0ng-value","authorization":"Bearer s0me-other-value"} ' + filler
    scrubbed, found = redact_text(single_line)
    assert found == ["credential-assignment", "http-authorization"]
    assert "s0me-l0ng-value" not in scrubbed
    assert "s0me-other-value" not in scrubbed


@pytest.mark.parametrize("offset", [-1, 0, 1, 2, 8, 64])
def test_a_credential_straddling_a_cut_in_unbroken_text_is_still_found(offset):
    """A secret placed to sit exactly across a chunk boundary, in text with no newline to cut on."""
    secret = 'API_KEY:"s0me-l0ng-value"'
    # A space before the key: a run of word characters longer than the key rule's 128-char prefix
    # would leave nothing to match, which would make this test pass for the wrong reason.
    lead = "x" * (redaction._CHUNK - offset - 1) + " "
    scrubbed, found = redact_text(lead + secret + "x" * redaction._CHUNK)
    assert found == ["credential-assignment"]
    assert "s0me-l0ng-value" not in scrubbed


# The one behavioural change the `_MAX_VALUE` caps made to the assignment rule: its key prefix went
# from an unbounded `[A-Za-z0-9_.-]*` to `{0,128}`. Everything else the caps touched only bounds a
# value's *length*; this one changes where a match may start.
_UNCAPPED_ASSIGNMENT = re.compile(
    r"(?P<key>\b[A-Za-z0-9_.-]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY)"
    r"\b[\"']?[ \t]*[=:][ \t]*)(?P<quote>[\"'])?(?!\[redacted:)"
    r"(?P<secret>(?(quote)[^\"'\n]{6,4096}|[^\s\"']{6,4096}))",
    re.IGNORECASE,
)

_PREFIXES = ["", " ", "{", '"', "x" * 5, "a.b-", "x" * 128, "x" * 129]
_KEYS = [
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "API_KEY",
    "API-KEY",
    "ACCESS_KEY",
    "PRIVATE_KEY",
    "token_count",
    "NOTASECRETLY",
    "aws_secret_access_key",
]
_SEPS = ["=", ":", " = ", "\t:\t"]
_QUOTES = ["", '"', "'"]
_VALUES = ["abcdef", "abc", "s0me-l0ng-value", "a b c def", "[redacted:x]", ""]
_TAILS = ["", '"', " tail", "\nnext=line"]


def test_capping_the_key_prefix_changed_nothing_but_the_long_prefix_case():
    """A differential check of the capped assignment rule against the uncapped one it replaced.

    A handful of hand-picked samples is not evidence about a regex change — the cases that matter
    are the ones nobody thought to write down. So this runs both spellings over every combination of
    prefix, key, separator, quote, value and tail and requires them to agree, then requires every
    disagreement to be explained by the single documented cause: a run of key-name characters longer
    than the 128-char prefix cap sitting immediately before the keyword, with no delimiter to break
    it. That shape does not occur in `.env`, JSON, YAML or a header, all of which put a quote,
    brace, comma, space or newline there — and it is what the cap buys.
    """
    capped = dict(redaction.PATTERNS)["credential-assignment"]

    def render(pattern, text):
        """The match with only its `secret` group replaced — what the rule actually decides."""
        return pattern.sub(lambda m: m.group(0)[: m.start("secret") - m.start()] + "<R>", text)

    compared = disagreed = 0
    for prefix, key, sep, quote, value, tail in itertools.product(_PREFIXES, _KEYS, _SEPS, _QUOTES, _VALUES, _TAILS):
        sample = f"{prefix}{key}{sep}{quote}{value}{tail}"
        compared += 1
        if render(capped, sample) == render(_UNCAPPED_ASSIGNMENT, sample):
            continue
        disagreed += 1
        # Explained only if the uncapped rule reached further left than 128 characters — measured
        # against the keyword it actually matched, since the keyword can sit inside the key name
        # (`aws_secret_access_key` matches on `ACCESS_KEY`, so `aws_secret_` counts as prefix too).
        uncapped = _UNCAPPED_ASSIGNMENT.search(sample)
        assert uncapped is not None, f"the capped rule matched where the uncapped one did not: {sample!r}"
        name = re.match(r"[A-Za-z0-9_.-]*", uncapped.group("key")).group(0)
        keyword = re.search(
            r"(?:SECRET|TOKEN|PASSWORD|PASSWD|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY)$", name, re.IGNORECASE
        )
        assert keyword is not None, f"no keyword in {name!r}"
        reach = len(name) - len(keyword.group(0))
        assert reach > 128, f"unexplained difference on {sample!r} (prefix reach {reach})"

    assert compared > 10_000, "the corpus must actually be a corpus"
    assert disagreed, "if nothing differs, the differential is not exercising the cap"


@pytest.mark.parametrize("quote", ["", '"'])
def test_a_value_past_the_cap_leaves_its_tail_standing(quote):
    """The exact residue of prefix-redaction, asserted rather than argued.

    The two open-ended rules take an arbitrary value, so `_MAX_VALUE` cannot mean "longer than this
    is not a credential" the way it does for a vendor format. Past the cap they match the first
    `_MAX_VALUE` characters and replace those — which leaves the *tail* of the secret in place, not
    nothing. A 5,000-character opaque token keeps its last 904 characters.

    That is a partial leak, and it is written down here so nobody has to re-derive it from the
    regex. What keeps it theoretical is that no real credential of that length reaches this rule:
    key material is PEM and matched whole with no cap at all, and a JWT — the one credential that
    genuinely runs to kilobytes — is matched by its own rule, which allows `_MAX_VALUE` per segment
    and so covers about 12 KB in one piece (see the JWT case below).
    """
    value = "a" * (redaction._MAX_VALUE + 904)
    scrubbed, found = redact_text(f"SECRET={quote}{value}{quote}")
    assert found == ["credential-assignment"]
    assert PLACEHOLDER.format(name="credential-assignment") in scrubbed
    residue = scrubbed.split("]")[-1].strip('"')
    assert len(residue) == 904, "the cap leaves exactly the overflow standing"
    assert residue == "a" * 904


def test_a_multi_kilobyte_jwt_is_still_withheld_whole():
    """The one real credential that runs past `_MAX_VALUE`, and the reason the cap stays theoretical:
    the JWT rule allows `_MAX_VALUE` per segment, so a 6.5 KB bearer token is matched in one piece."""
    jwt = "eyJhbGciOi" + "a" * 3000 + "." + "b" * 3000 + "." + "c" * 500
    scrubbed, found = redact_text(f"Authorization: Bearer {jwt}")
    assert found == ["jwt"]
    for run in ("a" * 100, "b" * 100, "c" * 100):
        assert run not in scrubbed


def test_a_cut_that_will_not_settle_says_so(caplog):
    """The fallback is correct-but-slow, so it puts the long stall back on the table. A stall an
    operator cannot explain is the thing to avoid; the log line is what makes it diagnosable."""
    with caplog.at_level(logging.WARNING):
        assert redaction._safe_cut("x" * 100, 10) == 10  # settles immediately, nothing logged
    assert caplog.text == ""


def test_a_cut_that_will_not_settle_degrades_to_one_chunk(monkeypatch, caplog):
    """`_safe_cut` chases a straddling match; chasing without a bound is how this turns quadratic.

    The bounded fallback returns the end of the text — one big chunk, slower and still correct.
    Correctness is the only direction this is allowed to fail in.
    """
    monkeypatch.setattr(redaction, "_MAX_CUT_ATTEMPTS", 0)
    monkeypatch.setattr(redaction, "_CUT_FALLBACK_WARNED", False)
    with caplog.at_level(logging.WARNING):
        assert redaction._safe_cut("x" * 100, 10) == 100
        assert redaction._safe_cut("x" * 100, 10) == 100
    assert caplog.text.count("would not settle") == 1, "the fallback must not warn once per chunk"


@pytest.mark.parametrize(
    ("value", "over"),
    [
        ("small", False),
        ("x" * (redaction.INLINE_SCAN_LIMIT + 1), True),
        (b"x" * (redaction.INLINE_SCAN_LIMIT + 1), True),
        ({"content": "x" * (redaction.INLINE_SCAN_LIMIT + 1)}, True),  # the shape a file-read returns
        ([{"chunk": "x" * 1024} for _ in range(200)], True),  # spread across many nodes, not one
        ({"a": ["b", {"c": 1, "d": None}]}, False),
        (12345, False),
    ],
)
def test_the_inline_limit_recognises_a_result_too_big_to_scan_on_the_loop(value, over):
    assert redaction.exceeds_inline_limit(value) is over


def test_the_probe_reads_no_more_than_the_limit_however_large_the_payload():
    """The guard must be cheaper than the scan it guards, or it is the same stall renamed.

    Asserted as a *count of bytes examined* rather than a duration, because that is the property —
    a timing assertion here would be flaky and would not say why it passed.
    """

    class CountingStr(str):
        examined = 0

        def __len__(self) -> int:
            type(self).examined += super().__len__()
            return super().__len__()

    payload = [CountingStr("x" * 4096) for _ in range(1000)]  # 4 MB
    assert redaction.exceeds_inline_limit(payload) is True
    assert CountingStr.examined <= redaction.INLINE_SCAN_LIMIT + 4096  # stops at the first byte past


def test_a_cyclic_structure_is_reported_over_the_limit_rather_than_hanging_the_probe():
    """The probe walks the same shapes the redactor does, so it meets the same self-reference.

    Over-the-limit is the right answer: the value cannot be measured, and `redact_value` is about to
    refuse it — so the refusal and the caller's fail-open logging happen off the event loop too.
    """
    node: dict = {"a": "x"}
    node["self"] = node
    assert redaction.exceeds_inline_limit(node) is True


def test_a_large_result_is_screened_off_the_event_loop(monkeypatch):
    """A big tool result must be scanned on a worker thread, and scanned just as thoroughly."""
    threads: list[str] = []
    real = redaction.redact_value

    def _record(value):
        threads.append(threading.current_thread().name)
        return real(value)

    monkeypatch.setattr("rb2.core.tools.redact_value", _record)

    async def _both():
        big = await _spec(padding=redaction.INLINE_SCAN_LIMIT).handler()
        small = await _spec().handler()
        return big, small

    big, small = asyncio.run(_both())
    for result in (big, small):
        assert "super-secret-value-here" not in result
        assert PLACEHOLDER.format(name="credential-assignment") in result
    assert threads[0] != threading.main_thread().name, "a large result must not be scanned on the loop"
    assert threads[1] == threading.main_thread().name, "a small result must not pay for a thread hop"


def test_a_cyclic_structure_fails_open_rather_than_blowing_the_stack():
    """A tool can return a self-referencing object; the depth bound must catch it as a clean
    refusal the caller's fail-open branch understands, not a RecursionError."""
    node: dict = {"a": 1}
    node["self"] = node
    with pytest.raises(RedactionLimitExceeded):
        redact_value(node)


def test_multibyte_text_survives_redaction_intact():
    """The span arithmetic is over `str` indices; getting it wrong would corrupt neighbouring
    characters rather than fail loudly."""
    text = "🔑 ключ CLAUDE_SECRET=sk-ant-api03-" + "z" * 40 + " 日本語"
    scrubbed, found = redact_text(text)
    assert found == ["anthropic-key"]
    assert scrubbed.startswith("🔑 ключ ")
    assert scrubbed.endswith(" 日本語")


def test_strict_failure_withholds_result_and_never_retries(monkeypatch, caplog):
    from rb2.core.tools import screened

    calls = []

    async def handler():
        calls.append(1)
        return "sensitive-result"

    def broken(value):
        raise RuntimeError("sensitive-result")

    monkeypatch.setattr("rb2.core.tools.redact_value", broken)
    result = asyncio.run(screened(handler, tool_name="probe")())
    assert "unavailable" in result and calls == [1]
    assert "sensitive-result" not in caplog.text


def test_strict_history_failure_and_fragmented_secret(monkeypatch):
    from rb2.core.store import redacted_events

    secret = "ghp_" + "a" * 36
    events = [{"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": part} for part in (secret[:8], secret[8:])]
    assert secret not in json.dumps(redacted_events(events, "c"))

    def broken(value):
        raise RuntimeError(secret)

    monkeypatch.setattr("rb2.core.store.redact_value", broken)
    assert secret not in json.dumps(redacted_events(events, "c"))


def test_strict_mode_rejects_disabled_scanning(monkeypatch):
    monkeypatch.setenv("RAGBITS_TOOL_RESULT_SCREEN", "off")
    with pytest.raises(ValueError, match="fail_open"):
        tool_result_screen_enabled()


def test_manually_constructed_raw_handler_uses_shared_screen(monkeypatch):
    from rb2.core.tools import ToolSpec

    async def raw():
        return "sensitive"

    def broken(value):
        raise RuntimeError("sensitive")

    monkeypatch.setattr("rb2.core.tools.redact_value", broken)
    spec = ToolSpec(
        name="manual", method_name="manual", description="test", parameters={}, handler=raw, raw_handler=raw
    )
    assert "unavailable" in asyncio.run(spec.raw_handler())


def test_opaque_sdk_paths_require_explicit_fail_open(monkeypatch):
    from rb2.adapter import require_screenable_path

    with pytest.raises(ValueError, match="native SDK"):
        require_screenable_path(opaque=True)
    require_screenable_path(opaque=False)
    monkeypatch.setenv("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")
    require_screenable_path(opaque=True)
