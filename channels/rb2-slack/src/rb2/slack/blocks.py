"""Markdown → Slack: a ``mrkdwn`` string, or Block Kit ``blocks`` with native tables (ADR 0178).

Agents write standard Markdown; ``chat.postMessage``'s ``text`` speaks Slack's own ``mrkdwn``
(``*bold*``, ``<url|label>``), where ``**bold**`` shows its asterisks and a table is a wall of pipes.
The streamed reply needs none of this — ``chat.startStream``'s ``markdown_text`` is Markdown — so
this module serves every reply that is *posted*: the fallback where Slack does not stream, and the
remainder of a stream that broke.

The mrkdwn conversion is vendored and simplified from ``markdown-to-mrkdwn`` 0.3.2 (MIT, fla9ua) —
https://github.com/fla9ua/markdown_to_mrkdwn — keeping only the core logic. On top of it,
:meth:`MarkdownConverter.to_blocks` renders Markdown tables as Slack ``markdown`` blocks, which Slack
turns into real tables, instead of code; prose goes into ``section`` blocks chunked at Slack's
3,000-character limit with code fences rebalanced across chunks, and the whole is capped at Slack's
per-message limits (blocks, characters, the tighter budget of ``markdown`` blocks) with a note when
something had to be dropped.

MIT License — Copyright (c) fla9ua (the upstream LICENSE). Permission is hereby granted, free of charge, to any person
obtaining a copy of this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to use, copy, modify,
merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to
whom the Software is furnished to do so, subject to the following conditions: The above copyright
notice and this permission notice shall be included in all copies or substantial portions of the
Software. THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES
OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations

import re
from typing import Any

from .i18n import tr

_TRIPLE_START = "%%BOLDITALIC_START%%"
_TRIPLE_END = "%%BOLDITALIC_END%%"

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(\s*)- \[([ ])\] (.+)", re.MULTILINE), r"\1• ☐ \3"),
    (re.compile(r"^(\s*)- \[([xX])\] (.+)", re.MULTILINE), r"\1• ☑ \3"),
    (re.compile(r"^(\s*)[-\*] (.+)", re.MULTILINE), r"\1• \2"),
    (re.compile(r"^(\s*)(\d+)\. (.+)", re.MULTILINE), r"\1\2. \3"),
    (re.compile(r"!\[.*?\]\((.+?)\)", re.MULTILINE), r"<\1>"),
    (re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", re.MULTILINE), r"_\1_"),
    (re.compile(r"^###### (.+?)\s*$", re.MULTILINE), r"*\1*"),
    (re.compile(r"^##### (.+?)\s*$", re.MULTILINE), r"*\1*"),
    (re.compile(r"^#### (.+?)\s*$", re.MULTILINE), r"*\1*"),
    (re.compile(r"^### (.+?)\s*$", re.MULTILINE), r"*\1*"),
    (re.compile(r"^## (.+?)\s*$", re.MULTILINE), r"*\1*"),
    (re.compile(r"^# (.+?)\s*$", re.MULTILINE), r"*\1*"),
    (re.compile(r"(^|\s)~\*\*(.+?)\*\*(\s|$)", re.MULTILINE), r"\1 *\2* \3"),
    (re.compile(r"(?<!\*)\*\*(.+?)\*\*(?!\*)", re.MULTILINE), r"*\1*"),
    (re.compile(r"__(.+?)__", re.MULTILINE), r"*\1*"),
    (re.compile(r"\[(.+?)\]\((.+?)\)", re.MULTILINE), r"<\2|\1>"),
    (re.compile(r"`(.+?)`", re.MULTILINE), r"`\1`"),
    (re.compile(r"^> (.+)", re.MULTILINE), r"> \1"),
    (re.compile(r"^(---|\*\*\*|___)$", re.MULTILINE), r"──────────"),
    (re.compile(r"~~(.+?)~~", re.MULTILINE), r"~\1~"),
]

# A table row is any line with at least one pipe; the delimiter row (``--- | ---``,
# outer pipes optional) is the reliable anchor. This tolerates the pipe-less and
# indented tables LLMs often emit — ``_normalize_table`` canonicalises them after.
_TABLE_ROW = r"[ \t]*[^\n]*\|[^\n]*"
_TABLE_DELIM = r"[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*"
_TABLE_RE = re.compile(rf"^{_TABLE_ROW}$\n^{_TABLE_DELIM}$(?:\n^{_TABLE_ROW}$)*", re.MULTILINE)
# A delimiter cell (``|---|``, ``|:-:|``) — its presence marks a line as a table, even
# when the whole table is flattened onto one line with ``| |`` between rows.
_INLINE_DELIM_RE = re.compile(r"\|\s*:?-+:?\s*\|")
_CODE_FENCE_RE = re.compile(r"^```(\w*)\s*$")
_TRIPLE_EMPHASIS_RE = re.compile(r"(?<!\*)\*\*\*([^*\n]+?)\*\*\*(?!\*)")
_TRIPLE_RESTORE_RE = re.compile(re.escape(_TRIPLE_START) + r"(.*?)" + re.escape(_TRIPLE_END))

_PLACEHOLDER_PREFIX = "%%TABLE_PLACEHOLDER_"
_CODE_FENCE = "```"

# Slack Block Kit limits (https://docs.slack.dev/reference/block-kit/blocks/).
_MAX_SECTION_CHARS = 3000  # section block mrkdwn text
_MAX_MARKDOWN_CHARS = 12_000  # single markdown block text (native tables and fenced code)
_MAX_MARKDOWN_TOTAL_CHARS = 12_000  # aggregate markdown block text per message (Slack rejects beyond this)
_MAX_TOTAL_CHARS = 40_000  # aggregate text across all blocks per message
_MAX_BLOCKS = 48  # Slack allows 50 blocks/message; leave headroom for a trailing context block
BLOCK_TRUNCATION_NOTE = "_… (response truncated)_"


class MarkdownConverter:
    """Converts standard Markdown into Slack's mrkdwn string or Block Kit blocks."""

    @staticmethod
    def to_mrkdwn(markdown: str) -> str:
        """Convert Markdown to a Slack mrkdwn string (tables kept as code blocks)."""
        if not markdown:
            return ""

        converted, raw_tables = MarkdownConverter._convert(markdown)
        for placeholder, table in raw_tables.items():
            converted = converted.replace(placeholder, f"```\n{table}\n```")
        return converted

    @staticmethod
    def to_blocks(markdown: str) -> list[dict[str, Any]]:
        """Convert Markdown to a Slack Block Kit ``blocks`` list.

        Prose renders as ``section`` blocks (identical to ``to_mrkdwn``). Markdown
        tables and fenced code render as ``markdown`` blocks (up to 12k chars each),
        which Slack turns into real tables / code blocks. A table too large for one
        ``markdown`` block falls back to fenced code split across ``markdown`` blocks.
        """
        return MarkdownConverter.to_blocks_checked(markdown)[0]

    @staticmethod
    def to_blocks_checked(markdown: str) -> tuple[list[dict[str, Any]], bool]:
        """Convert Markdown to blocks and report whether they overflow Slack's limits.

        Returns:
            The blocks (see :meth:`to_blocks`) and whether content had to be dropped
            to keep the message sendable — the signal the renderer uses to offload the body
            into an attached file instead of posting it truncated.
        """
        if not markdown:
            return [], False

        converted, raw_tables = MarkdownConverter._convert(markdown)
        blocks: list[dict[str, Any]] = []
        prose: list[str] = []
        code: list[str] = []
        in_fence = False

        def _flush_prose() -> None:
            if prose:
                blocks.extend(MarkdownConverter._section_blocks("\n".join(prose)))  # already converted
                prose.clear()

        def _flush_code() -> None:
            if code:
                blocks.extend(MarkdownConverter._code_blocks("\n".join(code)))
                code.clear()

        for line in converted.split("\n"):
            table = raw_tables.get(line) if line.startswith(_PLACEHOLDER_PREFIX) else None
            if table is not None:
                _flush_prose()
                blocks.extend(MarkdownConverter._table_blocks(table))
                continue
            if _CODE_FENCE_RE.match(line):
                if in_fence:
                    code.append(line)
                    _flush_code()
                else:
                    _flush_prose()
                    code.append(line)
                in_fence = not in_fence
                continue
            (code if in_fence else prose).append(line)

        _flush_prose()
        _flush_code()

        return MarkdownConverter._cap_blocks(blocks)

    @staticmethod
    def _block_text_len(block: dict[str, Any]) -> int:
        """Character count of a block's text (``section`` nests it; ``markdown`` is flat)."""
        text = block.get("text", "")
        if isinstance(text, dict):
            return len(str(text.get("text", "")))
        return len(str(text))

    @staticmethod
    def _cap_blocks(blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
        """Cap blocks to Slack's per-message limits, appending a truncation note when cut.

        Slack rejects the whole message (``msg_blocks_too_long``) when there are too many
        blocks or their combined text is too large — ``markdown`` blocks (tables/code) have
        a much tighter aggregate budget than ``section`` blocks. Dropping the overflow keeps
        the answer sendable instead of the caller showing a generic error. At least the first
        block is always kept, since Slack accepts a single block at its per-block limit.

        Returns:
            The blocks that fit, and whether anything was dropped.
        """
        note = {"type": "section", "text": {"type": "mrkdwn", "text": tr(BLOCK_TRUNCATION_NOTE)}}
        kept: list[dict[str, Any]] = []
        total = 0
        markdown_total = 0
        truncated = False
        for block in blocks:
            block_len = MarkdownConverter._block_text_len(block)
            is_markdown = block.get("type") == "markdown"
            over_count = len(kept) >= _MAX_BLOCKS - 1
            over_total = total + block_len > _MAX_TOTAL_CHARS
            over_markdown = is_markdown and markdown_total + block_len > _MAX_MARKDOWN_TOTAL_CHARS
            if kept and (over_count or over_total or over_markdown):
                truncated = True
                break
            kept.append(block)
            total += block_len
            if is_markdown:
                markdown_total += block_len
        if truncated:
            kept.append(note)
        return kept, truncated

    @staticmethod
    def _convert(markdown: str) -> tuple[str, dict[str, str]]:
        """Convert Markdown to mrkdwn, replacing each real table with a placeholder line.

        Returns the converted text (tables swapped for placeholder lines) and a map
        of placeholder to the table's *raw* Markdown. Tables inside code fences are
        left in place. Shared core behind ``to_mrkdwn`` and ``to_blocks``.
        """
        text = MarkdownConverter._expand_flattened_tables(markdown.strip())
        raw_tables: dict[str, str] = {}

        def _stash_table(match: re.Match[str]) -> str:
            original = match.group(0)
            text_before = text[: match.start()]
            in_code = sum(1 for line in text_before.split("\n") if re.match(r"^```\w*\s*$", line.strip())) % 2 != 0
            if in_code:
                return original
            placeholder = f"{_PLACEHOLDER_PREFIX}{hash(original)}%%"
            raw_tables[placeholder] = MarkdownConverter._normalize_table(original)
            return placeholder

        text = _TABLE_RE.sub(_stash_table, text)

        in_code_block = False
        converted: list[str] = []
        for line in text.splitlines():
            if line.startswith(_PLACEHOLDER_PREFIX) and line.endswith("%%"):
                converted.append(line)
                continue

            fence = _CODE_FENCE_RE.match(line)
            if fence:
                in_code_block = not in_code_block
                lang = fence.group(1)
                converted.append(f"```{lang}" if in_code_block and lang else "```")
                continue

            if in_code_block:
                converted.append(line)
                continue

            result = _TRIPLE_EMPHASIS_RE.sub(lambda m: f"{_TRIPLE_START}{m.group(1)}{_TRIPLE_END}", line)
            for pattern, replacement in _PATTERNS:
                result = pattern.sub(replacement, result)
            result = _TRIPLE_RESTORE_RE.sub(r"*_\1_*", result)
            converted.append(result.rstrip())

        return "\n".join(converted), raw_tables

    @staticmethod
    def _expand_flattened_tables(text: str) -> str:
        """Split single-line ("flattened") tables back onto multiple lines.

        LLMs sometimes emit a whole table on one line with ``| |`` between rows. Only
        lines containing a ``|---|`` delimiter cell are touched, so normal table rows
        with legitimately empty cells are left alone; the normal table logic then applies.
        """
        out: list[str] = []
        in_code = False
        for line in text.split("\n"):
            if re.match(r"^```\w*\s*$", line.strip()):
                in_code = not in_code
                out.append(line)
            elif not in_code and _INLINE_DELIM_RE.search(line):
                out.append(re.sub(r"\|[ \t]+\|", "|\n|", line))
            else:
                out.append(line)
        return "\n".join(out)

    @staticmethod
    def _normalize_table(table: str) -> str:
        """Canonicalise a Markdown table so Slack renders it natively.

        Strips indentation and adds the outer ``|`` pipes that Slack's native table
        renderer requires but LLMs often omit. Cell contents are left untouched.
        """
        rows: list[str] = []
        for raw_line in table.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if not line.startswith("|"):
                line = f"| {line}"
            if not line.endswith("|"):
                line = f"{line} |"
            rows.append(line)
        return "\n".join(rows)

    @staticmethod
    def _table_blocks(table: str) -> list[dict[str, Any]]:
        """Render a raw Markdown table as a native ``markdown`` block, or fenced code if too large."""
        if len(table) <= _MAX_MARKDOWN_CHARS:
            return [{"type": "markdown", "text": table}]
        return MarkdownConverter._code_blocks(f"{_CODE_FENCE}\n{table}\n{_CODE_FENCE}")

    @staticmethod
    def _code_blocks(fenced_text: str) -> list[dict[str, Any]]:
        """Render fenced code as ``markdown`` blocks (single block up to 12k chars).

        Slack renders fenced code inside a ``markdown`` block as one code block, so
        this avoids the fragmentation that ``section`` blocks (3k limit) would cause.
        Content beyond 12k is split into further blocks with fences kept balanced.
        """
        text = fenced_text.strip("\n")
        if not text.strip():
            return []
        return [
            {"type": "markdown", "text": chunk} for chunk in MarkdownConverter._chunk_lines(text, _MAX_MARKDOWN_CHARS)
        ]

    @staticmethod
    def _split_long_line(line: str, max_len: int) -> list[str]:
        """Hard-split a single line into pieces of at most ``max_len`` chars."""
        if len(line) <= max_len:
            return [line]
        return [line[i : i + max_len] for i in range(0, len(line), max_len)]

    @staticmethod
    def _chunk_lines(text: str, limit: int) -> list[str]:
        """Split ``text`` into chunks of at most ``limit`` chars, breaking on line boundaries.

        Code fences stay balanced across chunks: when a split falls inside a ``` block the
        chunk is closed with ``` and the next chunk reopens it, so every chunk is valid
        mrkdwn on its own. A line longer than the budget is hard-split so no content is lost.
        """
        chunks: list[str] = []
        current: list[str] = []
        length = 0
        in_fence = False
        max_segment = limit - 2 * (len(_CODE_FENCE) + 1)

        def _flush() -> None:
            nonlocal current, length
            if not current:
                return
            chunks.append("\n".join([*current, _CODE_FENCE] if in_fence else current))
            current = [_CODE_FENCE] if in_fence else []
            length = len(_CODE_FENCE) if in_fence else 0

        for line in text.split("\n"):
            for segment in MarkdownConverter._split_long_line(line, max_segment):
                reserve = len(_CODE_FENCE) + 1 if in_fence else 0
                projected = length + (1 if current else 0) + len(segment)
                if current and projected + reserve > limit:
                    _flush()
                    projected = length + (1 if current else 0) + len(segment)
                current.append(segment)
                length = projected
                if _CODE_FENCE_RE.match(segment):
                    in_fence = not in_fence
        _flush()
        return chunks

    @staticmethod
    def _section_blocks(mrkdwn_text: str) -> list[dict[str, Any]]:
        text = mrkdwn_text.strip("\n")
        if not text.strip():
            return []
        return [
            {"type": "section", "text": {"type": "mrkdwn", "text": chunk}}
            for chunk in MarkdownConverter._chunk_lines(text, _MAX_SECTION_CHARS)
        ]


# --- small Block Kit pieces the renderer composes -------------------------------------------------

#: Slack allows 50 blocks in one message; the answer is capped below that (``_MAX_BLOCKS``), and what
#: follows it — the footer — fills what is left.
MAX_MESSAGE_BLOCKS = 50
_MAX_CONTEXT_ELEMENTS = 10  # a context block's element limit
_BROADCAST_RE = re.compile(r"<!(here|channel|everyone)(?:\|[^>]*)?>|<!subteam\^[A-Z0-9]+(?:\|([^>]*))?>")


def escape_mrkdwn(text: str) -> str:
    """``text`` safe to put inside mrkdwn: Slack's three control characters escaped, so a name an
    event carries (a file's, a connection's) cannot become a link or a mention."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def defuse_broadcasts(text: str) -> str:
    """``text`` with Slack's broadcast mentions (``<!here>``, ``<!channel>``, ``<!everyone>``, a
    user-group ``<!subteam^…>``) turned into plain words: what an agent writes — or what a prompt
    talked it into writing — must not notify a whole channel."""

    def plain(match: re.Match[str]) -> str:
        if match.group(1):
            return f"@{match.group(1)}"
        return "@" + (match.group(2) or "group").lstrip("@")

    return _BROADCAST_RE.sub(plain, text)


def context_block(mrkdwn: str) -> dict[str, Any]:
    """One line of small print under a message — where a note about the answer goes."""
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": mrkdwn[:_MAX_SECTION_CHARS]}]}


def section_block(mrkdwn: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": mrkdwn[:_MAX_SECTION_CHARS]}}


def with_footer(blocks: list[dict[str, Any]], footer: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``blocks`` followed by ``footer``, within Slack's 50 blocks a message: a footer that does not
    fit as it is is folded into one context block of its lines, and that block into what room is
    left — the answer is never the part dropped."""
    if not footer:
        return blocks
    room = MAX_MESSAGE_BLOCKS - len(blocks)
    if len(footer) <= room:
        return [*blocks, *footer]
    if room <= 0:
        return blocks
    lines = [element for block in footer for element in _context_elements(block)]
    return [*blocks, {"type": "context", "elements": lines[:_MAX_CONTEXT_ELEMENTS]}]


def _context_elements(block: dict[str, Any]) -> list[dict[str, Any]]:
    if block.get("type") == "context":
        return list(block.get("elements") or [])
    text = block.get("text")
    if isinstance(text, dict) and text.get("text"):
        return [{"type": "mrkdwn", "text": str(text["text"])[:_MAX_SECTION_CHARS]}]
    return []


__all__ = [
    "BLOCK_TRUNCATION_NOTE",
    "MAX_MESSAGE_BLOCKS",
    "MarkdownConverter",
    "context_block",
    "defuse_broadcasts",
    "escape_mrkdwn",
    "section_block",
    "with_footer",
]
