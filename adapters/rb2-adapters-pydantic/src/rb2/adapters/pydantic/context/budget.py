"""How many tokens a conversation may hold before it is compacted (ADR 0157)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ContextSettings:
    """The app's choices for context management. Every fraction is of the budget unless it says otherwise.

    The budget is ``min(window_fraction × model window, cap_tokens)``: the 0.9 is Codex's rule, the
    cap is a cost choice for models whose window is far larger than a chat needs.
    """

    cap_tokens: int = 200_000
    window_fraction: float = 0.9
    """Share of the model's window that counts as the budget (before the cap)."""
    target_fraction: float = 0.4
    """Where compaction aims, well below the trigger so it does not fire again on the next request."""
    prepare_fraction: float = 0.6
    """Usage after a turn from which the summary is prepared in the background."""
    keep_tokens: int = 20_000
    """The recent messages, and the earlier user messages, a summary keeps word for word."""
    clear_keep_pairs: int = 3
    """Tool call/result pairs that keep their result when older results are cleared."""
    clear_min_tokens: int = 5_000
    """Clearing tool results only when it frees at least this much, so the prompt cache is not broken for less."""
    clamp_part_chars: int = 40_000
    """An assistant text or tool-call argument longer than this is clamped to its head and tail."""
    spill_over_chars: int = 20_000
    """A tool result longer than this is stored in the cache and the model gets a preview and a handle."""
    spill_preview_chars: int = 2_000
    spill_ttl_seconds: float = 3_600
    summary_ttl_seconds: float = 86_400
    max_background_summaries: int = 2
    """Summaries prepared at the same time, so background work does not compete with live turns."""

    def __post_init__(self) -> None:
        if self.cap_tokens < 1:
            raise ValueError("cap_tokens must be positive")
        if not 0 < self.window_fraction <= 1:
            raise ValueError("window_fraction must be in (0, 1]")
        if not 0 < self.target_fraction < self.prepare_fraction <= 1:
            raise ValueError("expected 0 < target_fraction < prepare_fraction <= 1")


@dataclass(frozen=True)
class ContextBudget:
    """The token budget of one model: the gauge's 100% and the point where compaction starts."""

    window_tokens: int
    settings: ContextSettings = ContextSettings()
    resolved: bool = True
    """``False`` when the window is a fallback guess rather than a known value."""

    @property
    def tokens(self) -> int:
        return min(int(self.window_tokens * self.settings.window_fraction), self.settings.cap_tokens)

    @property
    def target_tokens(self) -> int:
        return int(self.tokens * self.settings.target_fraction)

    @property
    def prepare_tokens(self) -> int:
        return int(self.tokens * self.settings.prepare_fraction)
