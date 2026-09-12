"""The shipped memory policy: its limits, its dedup rule, its budget and its rendering."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from rb2.memory import (
    MemoryCandidate,
    MemoryEntry,
    MemoryLayer,
    MemoryPolicy,
    MemoryProvenance,
    MemoryTurn,
    MemoryType,
    explicit_request_extractor,
)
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
