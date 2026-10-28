"""Markdown → Slack (ADR 0178): tables become native ``markdown`` blocks, prose becomes ``section``
blocks under Slack's 3,000-character limit with code fences balanced, the per-message caps hold
with a note when something is cut, and a long answer splits into a valid-Markdown lead and the whole."""

from __future__ import annotations

from rb2.slack.blocks import BLOCK_TRUNCATION_NOTE, MarkdownConverter
from rb2.slack.long_answer import TRUNCATED_NOTE, closed, cut_at_line, split, truncate

TABLE = "| City | Days |\n|---|---|\n| Kraków | 3 |\n| Gdańsk | 2 |"


def test_mrkdwn_speaks_slacks_dialect() -> None:
    assert MarkdownConverter.to_mrkdwn("# Plan\n**bold**, *it*, [site](https://x.example)") == (
        "*Plan*\n*bold*, _it_, <https://x.example|site>"
    )


def test_a_table_is_a_markdown_block_between_sections() -> None:
    blocks = MarkdownConverter.to_blocks(f"Here:\n\n{TABLE}\n\nEnjoy.")
    assert [block["type"] for block in blocks] == ["section", "markdown", "section"]
    assert blocks[1]["text"] == TABLE


def test_a_pipe_less_table_is_given_its_outer_pipes() -> None:
    (block,) = MarkdownConverter.to_blocks("City | Days\n--- | ---\nKraków | 3")
    assert block == {"type": "markdown", "text": "| City | Days |\n| --- | --- |\n| Kraków | 3 |"}


def test_long_prose_is_chunked_at_slacks_section_limit_with_fences_balanced() -> None:
    code = "```\n" + "\n".join(f"line {i:05d} " + "x" * 40 for i in range(200)) + "\n```"
    blocks = MarkdownConverter._section_blocks("intro\n" + code)
    assert len(blocks) > 1
    for block in blocks:
        text = block["text"]["text"]
        assert len(text) <= 3000
        assert text.count("```") % 2 == 0


def test_too_many_tables_are_cut_with_a_note_and_reported() -> None:
    markdown = "\n\n".join(f"Table {i}\n\n{TABLE}" for i in range(80))
    blocks, cut = MarkdownConverter.to_blocks_checked(markdown)
    assert cut
    assert len(blocks) <= 48
    assert blocks[-1]["text"]["text"] == BLOCK_TRUNCATION_NOTE


def test_an_answer_that_fits_is_not_split() -> None:
    assert split("short", limit=1000) is None


def test_a_long_answer_splits_into_a_lead_cut_at_a_line_and_the_whole() -> None:
    body = "\n".join(f"Paragraph {i}: " + "words " * 20 for i in range(100))
    long = split(body, limit=1000)
    assert long is not None
    assert long.document == body.strip()
    assert len(long.lead) + len(long.note) + 2 <= 1000
    assert long.lead.endswith("…") and body.startswith(long.lead[:-1])
    assert long.filename.endswith(".md")


def test_a_lead_cut_inside_a_fence_closes_it() -> None:
    body = "Intro\n```python\n" + "\n".join(f"x = {i}" for i in range(500)) + "\n```"
    long = split(body, limit=1000)
    assert long is not None
    assert long.lead.count("```") % 2 == 0


def test_truncation_keeps_a_note_and_the_limit() -> None:
    text = truncate("word " * 1000, 1000)
    assert len(text) <= 1000 and text.endswith(TRUNCATED_NOTE)


def test_the_stream_cut_and_fence_closing_helpers() -> None:
    assert cut_at_line("a\nbb\nccc", 6) == "a\nbb"
    assert cut_at_line("short", 10) == "short"
    assert closed("```py\nx") == "```py\nx\n```"
    assert closed("plain") == "plain"


# --- the pieces the renderer composes -----------------------------------------------------------------


def test_names_from_events_cannot_become_links_or_mentions() -> None:
    from rb2.slack.blocks import escape_mrkdwn

    assert escape_mrkdwn("Q&A <!here> <https://x|y>") == "Q&amp;A &lt;!here&gt; &lt;https://x|y&gt;"


def test_broadcast_mentions_are_defused_and_user_mentions_kept() -> None:
    from rb2.slack.blocks import defuse_broadcasts

    text = "<!here> <!channel|channel> <!everyone> <!subteam^S1|@ops> <!subteam^S2> <@U123> <!date^1|x>"
    assert defuse_broadcasts(text) == "@here @channel @everyone @ops @group <@U123> <!date^1|x>"


def test_a_footer_never_pushes_a_message_past_fifty_blocks_or_drops_the_answer() -> None:
    from rb2.slack.blocks import MAX_MESSAGE_BLOCKS, context_block, section_block, with_footer

    answer = [section_block(f"part {i}") for i in range(48)]
    footer = [context_block(f"note {i}") for i in range(5)]
    blocks = with_footer(answer, footer)
    assert len(blocks) <= MAX_MESSAGE_BLOCKS and blocks[:48] == answer
    assert [e["text"] for e in blocks[-1]["elements"]] == [f"note {i}" for i in range(5)]
    assert with_footer(answer[:2], footer) == [*answer[:2], *footer]
    full = [section_block("x")] * MAX_MESSAGE_BLOCKS
    assert with_footer(full, footer) == full
