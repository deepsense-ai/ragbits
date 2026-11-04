"""What a native Slack stream carries besides text: typed ``chunks`` for ``chat.startStream`` /
``chat.appendStream`` / ``chat.stopStream`` (``docs.slack.dev/reference/methods/chat.startStream``).

A stream is in one of two modes for its whole life: Markdown (``markdown_text`` on every call — what
:meth:`~rb2.slack.client.SlackClient.start_stream` and friends send) or chunks (what
:class:`~rb2.slack.client.AgentClient`'s ``open_stream`` / ``append_chunks`` / ``close_stream``
send). Slack refuses a stream that mixes them (``streaming_mode_mismatch``), so a renderer picks one
when it opens the stream; :class:`MarkdownText` is how text rides a chunk stream.

The shapes are frozen dataclasses rather than ``slack_sdk`` models so the renderer and its tests
depend on this module, not on the SDK, and each turns itself into Slack's JSON with ``payload()``.
Slack's limits apply per stream, not per call: 12,000 characters of Markdown in all, 50 unique task
ids, 50 sources per task, 50 blocks through chunks (and 50 more in ``close_stream``'s ``blocks``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

#: A task's state. ``pending`` tasks are not shown in the ``timeline`` display mode.
TaskStatus = Literal["pending", "in_progress", "complete", "error"]
#: How task updates render: ``timeline`` interleaves one card per task with the text; ``plan``
#: gathers them in one plan block whose title :class:`PlanUpdate` sets.
TaskDisplayMode = Literal["timeline", "plan"]
TASK_DISPLAY_MODES: tuple[TaskDisplayMode, ...] = get_args(TaskDisplayMode)

MAX_TASKS_PER_STREAM = 50
MAX_SOURCES_PER_TASK = 50
MAX_BLOCKS_PER_CHUNK = 50


@dataclass(frozen=True)
class MarkdownText:
    """Markdown appended to the message so far."""

    text: str

    def payload(self) -> dict[str, Any]:
        return {"type": "markdown_text", "text": self.text}


@dataclass(frozen=True)
class Source:
    """A link a task cites."""

    url: str
    text: str

    def payload(self) -> dict[str, Any]:
        return {"type": "url", "url": self.url, "text": self.text}


@dataclass(frozen=True)
class TaskUpdate:
    """A task card's state — created by its first update, changed by every later one with the same
    ``id`` (a tool call's id is a natural one)."""

    id: str
    title: str
    status: TaskStatus
    details: str | None = None
    output: str | None = None
    sources: tuple[Source, ...] = field(default=())

    def __post_init__(self) -> None:
        if len(self.sources) > MAX_SOURCES_PER_TASK:
            # Slack refuses the whole call (`invalid_arguments`), not just the extra sources.
            raise ValueError(f"a task cites at most {MAX_SOURCES_PER_TASK} sources")

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": "task_update", "id": self.id, "title": self.title, "status": self.status}
        if self.details is not None:
            out["details"] = self.details
        if self.output is not None:
            out["output"] = self.output
        if self.sources:
            out["sources"] = [source.payload() for source in self.sources]
        return out


@dataclass(frozen=True)
class PlanUpdate:
    """The plan block's title (``task_display_mode="plan"``)."""

    title: str

    def payload(self) -> dict[str, Any]:
        return {"type": "plan_update", "title": self.title}


@dataclass(frozen=True)
class BlocksChunk:
    """Block Kit blocks inside the stream; a block whose ``block_id`` repeats replaces the earlier
    one. Past 50 blocks in one array Slack drops the rest, so more is refused here."""

    blocks: tuple[dict[str, Any], ...]

    def __post_init__(self) -> None:
        if len(self.blocks) > MAX_BLOCKS_PER_CHUNK:
            raise ValueError(f"one blocks chunk carries at most {MAX_BLOCKS_PER_CHUNK} blocks")

    def payload(self) -> dict[str, Any]:
        return {"type": "blocks", "blocks": [dict(block) for block in self.blocks]}


Chunk = MarkdownText | TaskUpdate | PlanUpdate | BlocksChunk


def chunk_payloads(chunks: Sequence[Chunk | Mapping[str, Any]]) -> list[dict[str, Any]]:
    """``chunks`` as the JSON array a stream method takes. A chunk already in Slack's JSON (a
    mapping, as a renderer may build it) passes through as it is."""
    return [dict(chunk) if isinstance(chunk, Mapping) else chunk.payload() for chunk in chunks]


@dataclass(frozen=True)
class SuggestedPrompt:
    """One prompt offered at the top of the agent's Messages tab: the ``title`` shown and the
    ``message`` sent when it is picked."""

    title: str
    message: str

    def __post_init__(self) -> None:
        if not self.title.strip() or not self.message.strip():
            raise ValueError("a suggested prompt needs a title and a message")

    def payload(self) -> dict[str, str]:
        return {"title": self.title, "message": self.message}


#: Slack offers at most four suggested prompts.
MAX_SUGGESTED_PROMPTS = 4
