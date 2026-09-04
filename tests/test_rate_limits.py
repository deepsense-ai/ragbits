"""The fixed-window request cap itself (ADR 0058) and the env knobs that size it.

The routes that use it are covered where they live — ``/agui`` in ``test_serve_api.py``, the
sharing routes in ``test_serve_shares.py``, the sign-in mint in ``test_auth_providers.py``. What is
worth pinning here is the counter's own behaviour, which every one of those depends on: that a
refusal does not extend its own window, that the map cannot grow without bound, and that ``0``
means "no cap" rather than "no requests".
"""

from __future__ import annotations

import pytest
from rb2.core import config as serve_config
from rb2.core.limits import FixedWindowLimit


def test_a_cap_admits_exactly_its_limit_then_says_how_long_to_wait() -> None:
    limit = FixedWindowLimit(limit=3, window_seconds=60)
    assert [limit.check("alice", now=100.0) for _ in range(3)] == [0, 0, 0]

    # The window opened at 100.0 and resets at 160.0, so 50 seconds from 110.0.
    assert limit.check("alice", now=110.0) == 50

    # A refusal is not an attempt: it neither counts nor restarts the window, so the wait keeps
    # shrinking rather than resetting on every retry.
    assert limit.check("alice", now=130.0) == 30
    # Never zero, and never longer than the window itself.
    assert limit.check("alice", now=159.99) == 1
    assert limit.check("bob", now=0.0) == 0


def test_a_windows_keys_are_independent() -> None:
    limit = FixedWindowLimit(limit=1, window_seconds=60)
    assert limit.check("alice", now=0.0) == 0
    assert limit.check("bob", now=0.0) == 0
    assert limit.check("alice", now=0.0) > 0


def test_the_window_resets_when_it_ages_out() -> None:
    limit = FixedWindowLimit(limit=1, window_seconds=60)
    assert limit.check("alice", now=0.0) == 0
    assert limit.check("alice", now=59.0) > 0
    assert limit.check("alice", now=60.0) == 0


def test_a_limit_of_zero_disables_the_cap_entirely() -> None:
    """0 disables — the same spelling RAGBITS_BUG_REPORTS_PER_HOUR has used since ADR 0016. Nothing is
    counted either, so a disabled cap cannot leak memory."""
    limit = FixedWindowLimit(limit=0)
    assert [limit.check("alice") for _ in range(50)] == [0] * 50
    assert limit._windows == {}


def test_aged_out_windows_are_evicted_so_the_map_stays_bounded() -> None:
    """The map is keyed by user id or source address — both supplied by the caller. Without the
    sweep it is an unbounded, attacker-controlled dict reachable from a route."""
    limit = FixedWindowLimit(limit=5, window_seconds=60)
    for i in range(100):
        limit.check(f"caller-{i}", now=0.0)
    assert len(limit._windows) == 100

    limit.check("someone-later", now=61.0)
    assert list(limit._windows) == ["someone-later"]


def test_the_cap_can_be_a_reader_so_the_env_stays_live() -> None:
    """Every knob in this project is read at use time, not at boot: an operator's change takes
    effect on the next request, and a test can set the variable after the app exists."""
    cap = {"value": 1}
    limit = FixedWindowLimit(limit=lambda: cap["value"], window_seconds=60)
    assert limit.check("alice", now=0.0) == 0
    assert limit.check("alice", now=0.0) > 0

    cap["value"] = 2
    assert limit.check("alice", now=0.0) == 0


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [(None, 120, False), ("5", 5, False), ("0", 0, False), ("-1", 120, True), ("lots", 120, True)],
)
def test_an_hourly_cap_reads_the_environment_loudly(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    raw: str | None,
    expected: int,
    warns: bool,
) -> None:
    """0 is a deliberate "no cap" and passes through; a negative value is a typo and falls back
    with a WARNING, so an operator who meant to disable a guard is not left thinking they did."""
    if raw is None:
        monkeypatch.delenv("RAGBITS_TURNS_PER_HOUR", raising=False)
    else:
        monkeypatch.setenv("RAGBITS_TURNS_PER_HOUR", raw)
    with caplog.at_level("WARNING", logger="serve"):
        assert serve_config.turns_per_hour() == expected
    assert ("ignoring malformed RAGBITS_TURNS_PER_HOUR" in caplog.text) is warns


def test_every_cap_has_a_default_and_an_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from rb2.auth.config import DEFAULT_SIGN_IN_STARTS_PER_HOUR, sign_in_starts_per_hour

    readers = {
        "RAGBITS_TURNS_PER_HOUR": (serve_config.turns_per_hour, serve_config.DEFAULT_TURNS_PER_HOUR),
        "RAGBITS_SHARE_ACTIONS_PER_HOUR": (
            serve_config.share_actions_per_hour,
            serve_config.DEFAULT_SHARE_ACTIONS_PER_HOUR,
        ),
        "RAGBITS_SHARE_LOOKUPS_PER_HOUR": (
            serve_config.share_lookups_per_hour,
            serve_config.DEFAULT_SHARE_LOOKUPS_PER_HOUR,
        ),
        "RAGBITS_SIGN_IN_STARTS_PER_HOUR": (sign_in_starts_per_hour, DEFAULT_SIGN_IN_STARTS_PER_HOUR),
    }
    for name, (reader, default) in readers.items():
        monkeypatch.delenv(name, raising=False)
        assert reader() == default
        monkeypatch.setenv(name, "7")
        assert reader() == 7
        monkeypatch.delenv(name, raising=False)
