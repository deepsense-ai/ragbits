"""The shipped memory policy: its limits, its dedup rule, its budget and its rendering."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from rb2.db import Database
from rb2.memory import (
    ConsentMode,
    MemoryCandidate,
    MemoryConsent,
    MemoryEntry,
    MemoryLayer,
    MemoryPolicy,
    MemoryProvenance,
    MemoryScreenUnavailable,
    MemoryService,
    MemoryStore,
    MemoryTurn,
    MemoryType,
    NoMemoryCipher,
    explicit_request_extractor,
    memory,
)
from rb2.memory.messages import MEMORY_SCREEN_UNAVAILABLE, MEMORY_WITHHELD_CREDENTIAL
from rb2.memory.policy import NOTES_BLOCK, REMEMBERED_BLOCK

NOW = datetime(2026, 9, 12, tzinfo=timezone.utc)


def _entry(id: str, content: str, **kw) -> MemoryEntry:
    fields = dict(
        id=id,
        tenant_id="t",
        user_id="alice",
        type=MemoryType.FACT,
        layer=MemoryLayer.INFERRED,
        content=content,
        provenance=MemoryProvenance.USER_TURN,
        source_conversation_id=None,
        confidence=0.9,
        use_count=0,
        last_used_at=NOW,
        reinforce_count=0,
        last_reinforced_at=None,
        valid_from=NOW - timedelta(days=1),
        valid_until=None,
        created_at=NOW - timedelta(days=1),
        updated_at=NOW - timedelta(days=1),
    )
    fields.update(kw)
    return MemoryEntry(**fields)


def test_validation_is_technical_limits_only():
    policy = MemoryPolicy()
    assert policy.validate(MemoryCandidate(content="   "), []) == "content is empty"
    assert "exceeds" in policy.validate(MemoryCandidate(content="x" * 281), [])
    assert "floor" in policy.validate(MemoryCandidate(content="ok", confidence=0.1), [])
    assert "explicitly" in policy.validate(MemoryCandidate(content="do X", type=MemoryType.INSTRUCTION), [])
    assert policy.validate(MemoryCandidate(content="Always respond in French."), []) is None
    assert policy.validate(MemoryCandidate(action="reinforce", target_id="a"), []) is None


def test_an_exact_restatement_becomes_a_reinforce_and_an_unknown_target_is_dropped():
    policy = MemoryPolicy()
    existing = [_entry("a", "Prefers  bullet points.")]

    resolved = policy.deduplicate(MemoryCandidate(content="prefers bullet points."), existing)
    assert resolved.action == "reinforce" and resolved.target_id == "a"
    assert policy.deduplicate(MemoryCandidate(action="update", target_id="ghost", content="x"), existing) is None
    assert policy.deduplicate(MemoryCandidate(content="something new"), existing).action == "create"


@pytest.mark.parametrize("restated", ["Prefers bullet points.", "prefers bullet points!", "“Prefers bullet points”"])
def test_a_restatement_that_differs_only_in_punctuation_reinforces_the_entry(restated):
    existing = [_entry("a", "Prefers bullet points")]

    resolved = MemoryPolicy().deduplicate(MemoryCandidate(content=restated), existing)

    assert (resolved.action, resolved.target_id) == ("reinforce", "a")


def test_symbols_still_tell_two_texts_apart():
    existing = [_entry("a", "Codes in C")]

    assert MemoryPolicy().deduplicate(MemoryCandidate(content="Codes in C++"), existing).action == "create"


def test_select_drops_expired_entries_and_trims_to_the_budget():
    from rb2.memory.policy import rendered_length

    policy = MemoryPolicy()
    stale = _entry("stale", "old note", type=MemoryType.NOTE, valid_from=NOW - timedelta(days=40))
    weak = _entry("weak", "w" * 60)
    strong = _entry("strong", "s" * 60, reinforce_count=3)
    # Room for one entry's line, not two: the least-reinforced one is dropped from the render.
    policy.max_render_chars = rendered_length([strong]) + 10

    kept = policy.select([stale, weak, strong], NOW)

    assert [e.id for e in kept] == ["strong"]


def test_render_splits_by_provenance_into_two_turn_blocks_and_escapes():
    policy = MemoryPolicy()
    inferred = _entry("i", "Works <b>remotely</b>", type=MemoryType.PREFERENCE)
    note = _entry("n", "Call me Ada", provenance=MemoryProvenance.USER_EDIT, layer=MemoryLayer.EXPLICIT)

    blocks = policy.render([inferred, note])

    assert [b.kind for b in blocks] == [REMEMBERED_BLOCK, NOTES_BLOCK]
    assert all(b.placement == "turn" for b in blocks)
    remembered = blocks[0].text()
    assert '<memory_group type="preference">' in remembered and "&lt;b&gt;remotely&lt;/b&gt;" in remembered
    assert '<note id="n"' in blocks[1].text() and "Call me Ada" in blocks[1].text()
    assert policy.render([]) == []


async def test_the_explicit_request_extractor_only_answers_a_request_to_remember():
    turn = lambda text: MemoryTurn("t", "alice", "c", text)  # noqa: E731

    assert await explicit_request_extractor(turn("Remember that I review PRs in the morning."), []) == [
        MemoryCandidate(
            content="I review PRs in the morning",
            type=MemoryType.FACT,
            trigger="Remember that I review PRs in the morning.",
        )
    ]
    assert await explicit_request_extractor(turn("What's the weather?"), []) == []
    assert await explicit_request_extractor(turn("remember:"), []) == []


# --- consent modes (ADR 0191) -------------------------------------------------------------------------


def test_the_default_consent_is_auto_only():
    consent = MemoryConsent()
    assert consent.default is ConsentMode.AUTO and consent.allowed == (ConsentMode.AUTO,)
    assert consent.choosable is False


@pytest.mark.parametrize(
    ("default", "allowed"),
    [
        (ConsentMode.ASK, (ConsentMode.AUTO,)),
        ("off", ("off",)),
        (ConsentMode.AUTO, (ConsentMode.AUTO, "off")),
        (ConsentMode.AUTO, ()),
    ],
)
def test_a_consent_outside_its_allowed_modes_is_refused(default, allowed):
    with pytest.raises(ValueError):
        MemoryConsent(default=default, allowed=allowed)


@pytest.mark.parametrize(("chosen", "expected"), [(None, ConsentMode.ASK), (ConsentMode.AUTO, ConsentMode.AUTO)])
def test_a_consent_resolves_to_the_users_choice_or_the_default(chosen, expected):
    consent = MemoryConsent(default=ConsentMode.ASK, allowed=(ConsentMode.ASK, ConsentMode.AUTO))
    assert consent.resolve(chosen) is expected


def test_a_choice_the_deployment_no_longer_allows_falls_back_to_the_default():
    consent = MemoryConsent(default=ConsentMode.ASK, allowed=(ConsentMode.ASK,))
    assert consent.resolve(ConsentMode.AUTO) is ConsentMode.ASK


def test_a_consent_spelled_in_plain_strings_reads_as_modes_and_counts_a_repeat_once():
    consent = MemoryConsent(default="ask", allowed=("ask", "auto", "ask"))  # type: ignore[arg-type]

    assert consent.default is ConsentMode.ASK
    assert consent.allowed == (ConsentMode.ASK, ConsentMode.AUTO)
    assert consent.resolve(None) is ConsentMode.ASK


def test_a_declaration_in_plain_strings_announces_its_consent_modes():
    extension = memory(cipher=NoMemoryCipher(), consent_default="ask", consent_allowed=["ask", "auto"])  # type: ignore[arg-type]

    assert extension.config()["consent"] == {"default": "ask", "allowed": ["ask", "auto"]}


@pytest.fixture
def policy() -> MemoryPolicy:
    return MemoryPolicy()


@pytest.fixture
def service(db_conn: Database, policy: MemoryPolicy) -> MemoryService:
    return MemoryService(store=MemoryStore(db_conn, NoMemoryCipher()), policy=policy)


class ClientScreen:
    """An application's redaction model, by its verdicts: it refuses a text naming a client, and
    records every text it is shown."""

    REFUSAL = "This names a client."

    def __init__(self) -> None:
        self.shown: list[str] = []

    async def __call__(self, content: str) -> str | None:
        self.shown.append(content)
        return self.REFUSAL if "Globex" in content else None


@pytest.fixture
def client_screen(policy: MemoryPolicy, monkeypatch: pytest.MonkeyPatch) -> ClientScreen:
    screen = ClientScreen()
    monkeypatch.setattr(policy, "screen", screen)
    return screen


async def test_resolve_withholds_a_credential_a_placeholder_and_what_the_screen_refuses(
    service: MemoryService, client_screen: ClientScreen
):
    resolved = await service.resolve(
        [
            MemoryCandidate(content="my password: hunter2222"),
            MemoryCandidate(content="my password is hunter2"),
            MemoryCandidate(content="Favorite client is [redacted:jwt]"),
            MemoryCandidate(content="Favorite client is Globex"),
            MemoryCandidate(content="Prefers tables"),
        ],
        [],
    )

    assert [candidate.content for candidate in resolved] == ["Prefers tables"]
    assert client_screen.shown == ["Favorite client is Globex", "Prefers tables"]


async def test_the_screen_judges_each_candidates_own_text_and_never_a_reinforce(
    service: MemoryService, client_screen: ClientScreen
):
    await service.resolve(
        [
            MemoryCandidate(content="Prefers tables"),
            MemoryCandidate(action="reinforce", target_id="e1"),
            MemoryCandidate(content="likes TEA."),
        ],
        [_entry("e1", "Likes tea")],
    )

    assert client_screen.shown == ["Prefers tables"]


async def test_resolve_keeps_only_reinforces_when_the_screen_cannot_judge(
    policy: MemoryPolicy, service: MemoryService, monkeypatch: pytest.MonkeyPatch
):
    async def unavailable(content: str) -> str | None:
        raise MemoryScreenUnavailable("the redaction model timed out")

    monkeypatch.setattr(policy, "screen", unavailable)

    resolved = await service.resolve(
        [MemoryCandidate(content="Prefers tables"), MemoryCandidate(action="reinforce", target_id="e1")],
        [_entry("e1", "Likes tea")],
    )

    assert [(candidate.action, candidate.target_id) for candidate in resolved] == [("reinforce", "e1")]


async def test_screened_keeps_what_ragbits_and_the_screen_both_pass_for_a_path_of_its_own(
    service: MemoryService, client_screen: ClientScreen
):
    kept = await service.screened(
        [
            MemoryCandidate(content="my PIN is 1234"),
            MemoryCandidate(content="Works with Globex"),
            MemoryCandidate(content="Prefers tables"),
            MemoryCandidate(action="reinforce", target_id="e1"),
        ]
    )

    assert [(candidate.action, candidate.content) for candidate in kept] == [
        ("create", "Prefers tables"),
        ("reinforce", ""),
    ]
    assert client_screen.shown == ["Works with Globex", "Prefers tables"]


async def test_a_resolution_says_why_once_per_reason_and_never_for_blank_text(
    service: MemoryService, client_screen: ClientScreen
):
    resolution = await service.resolution(
        [
            MemoryCandidate(content="my password is hunter2"),
            MemoryCandidate(content="   "),
            MemoryCandidate(content="Favorite client is Globex"),
            MemoryCandidate(content="Works with Globex"),
            MemoryCandidate(content="Prefers tables"),
        ],
        [],
    )

    assert [candidate.content for candidate in resolution.kept] == ["Prefers tables"]
    assert resolution.refusals == [MEMORY_WITHHELD_CREDENTIAL, ClientScreen.REFUSAL]


async def test_a_resolution_says_the_screen_could_not_judge(
    policy: MemoryPolicy, service: MemoryService, monkeypatch: pytest.MonkeyPatch
):
    async def unavailable(content: str) -> str | None:
        raise MemoryScreenUnavailable("the redaction model timed out")

    monkeypatch.setattr(policy, "screen", unavailable)

    resolution = await service.resolution([MemoryCandidate(content="Prefers tables")], [])

    assert resolution.kept == [] and resolution.refusals == [MEMORY_SCREEN_UNAVAILABLE]


async def test_resolve_passes_a_reinforce_which_carries_no_text_of_its_own(service: MemoryService):
    resolved = await service.resolve([MemoryCandidate(action="reinforce", target_id="e1")], [_entry("e1", "Likes tea")])

    assert [(candidate.action, candidate.target_id) for candidate in resolved] == [("reinforce", "e1")]


async def test_resolve_keeps_one_of_two_candidates_that_say_the_same(service: MemoryService):
    resolved = await service.resolve(
        [
            MemoryCandidate(content="Works from Krakow"),
            MemoryCandidate(content="works from Krakow."),
            MemoryCandidate(action="reinforce", target_id="e1"),
            MemoryCandidate(action="reinforce", target_id="e1"),
        ],
        [_entry("e1", "Likes tea")],
    )

    assert [(candidate.action, candidate.content) for candidate in resolved] == [
        ("create", "Works from Krakow"),
        ("reinforce", ""),
    ]


async def test_resolve_validates_deduplicates_and_caps_without_writing(policy: MemoryPolicy, service: MemoryService):
    policy.max_candidates_per_turn = 2
    existing = [_entry("e1", "Likes tea")]

    proposed = await service.resolve(
        [
            MemoryCandidate(content=""),
            MemoryCandidate(content="Always answer in French", type=MemoryType.INSTRUCTION),
            MemoryCandidate(content="likes  TEA"),
            MemoryCandidate(content="Works from Krakow"),
            MemoryCandidate(content="Reviews PRs in the morning"),
        ],
        existing,
    )

    assert [(c.action, c.target_id, c.content) for c in proposed] == [
        ("reinforce", "e1", ""),
        ("create", None, "Works from Krakow"),
    ]
