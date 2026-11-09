"""The Reports section of the conversation list: where a filer finds the excerpts they shared."""

from __future__ import annotations

from typing import Any

from rb2.db import Database
from rb2.ext import ConversationReads

from .excerpt import EXCERPT_SDK

SECTION_ID = "reports"
SECTION_TITLE = "Reports by you"
DELETE_HINT = "The reviewers lose access to what this report shared. The report itself is kept."


class ReportsSectionHooks(ConversationReads):
    """Moves the caller's own excerpts out of the owned list into a ``reports`` section (ADR 0183).

    The section sits at the very bottom of the list (after "shared with you"), is collapsible and starts
    collapsed: a filer opens it when they want to see or take back what they shared.

    The filer owns an excerpt (so it can be deleted) yet core reports it as ``permission: "read"``, in the
    list and in the read, because its ``sdk`` is one the extension reserves (ADR 0185); this hook only
    places it.

    A read hook (``Server.conversation_reads``, ADR 0257), not a turn hook. The excerpts leave
    ``payload["conversations"]``, so search reaches them only where the application makes the section
    ``searchable`` (ADR 0113, ADR 0183). It is off by default: an excerpt copies turns its source
    conversation still holds, so a search would match both. A reviewer's excerpt is not the reviewer's
    own (``owned`` is false), so it stays under "shared with you".
    """

    def __init__(self, delete_hint: str = DELETE_HINT, *, searchable: bool = False) -> None:
        self.delete_hint = delete_hint
        self.searchable = searchable

    async def augment_conversation_list(self, principal: Any, db: Database, payload: dict) -> dict:
        rows = payload.get("conversations", [])
        excerpts = [row for row in rows if row.get("owned") and row.get("sdk") == EXCERPT_SDK]
        if not excerpts:
            return payload
        moved = {row["conversation_id"] for row in excerpts}
        payload["conversations"] = [row for row in rows if row["conversation_id"] not in moved]
        payload["sections"] = [
            *payload.get("sections", []),
            {
                "id": SECTION_ID,
                "title": SECTION_TITLE,
                "conversations": excerpts,
                "actions": ["delete"],
                "delete_hint": self.delete_hint,
                "placement": "after_shared",
                "collapsible": True,
                "collapsed": True,
                "searchable": self.searchable,
            },
        ]
        return payload
