"""Answer customer questions from help_centre_data/faq.md, and say when it has no answer.

The FAQ is read when the server starts: restart after editing it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

FAQ = Path(__file__).with_name("help_centre_data") / "faq.md"
MAX_RESULTS = 3
COMMON_WORDS = frozenset(
    "about and any are can did does for from get has have how into not our that the their them there they this was"
    " what when where which who why will with you your".split()
)

INSTRUCTIONS = """\
When the user asks about orders, delivery, payment, returns or their account:
- Call search_help_centre first, with the question's main words. Answer only from the entries it returns.
- End the answer with the title of each entry you used, like this: Source: Returns.
- If no entry answers the question, say that the help centre does not cover it. Do not guess.
"""


def _words(text: str) -> set[str]:
    """The words worth matching, cut to five letters so that "returns" finds "returning"."""
    words = re.findall(r"\w+", text.lower())
    return {word[:5] for word in words if len(word) > 2 and word not in COMMON_WORDS}


def _entries() -> list[dict[str, str]]:
    """The FAQ's entries: each `## Title` and the text under it."""
    sections = FAQ.read_text(encoding="utf-8").split("\n## ")[1:]
    parts = [section.partition("\n") for section in sections]
    return [{"title": title.strip(), "text": text.strip()} for title, _, text in parts]


ENTRIES = _entries()


def search_help_centre(query: str) -> dict[str, Any]:
    """Search the help centre and return the entries that match best.

    Args:
        query: The main words of the question, for example "return a damaged item".
    """
    wanted = _words(query)
    scored = [(len(wanted & _words(f"{entry['title']} {entry['text']}")), entry) for entry in ENTRIES]
    # sorted() keeps the file's order between entries that match equally well.
    best = sorted((pair for pair in scored if pair[0]), key=lambda pair: -pair[0])[:MAX_RESULTS]
    if not best:
        return {"entries": [], "note": "Nothing matches.", "titles": [entry["title"] for entry in ENTRIES]}
    return {"entries": [entry for _, entry in best]}


TOOLS = [search_help_centre]
