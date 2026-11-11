"""The breakdown's turn hooks: a ``/deep-dive <id>`` turn binds its conversation to the section.

The binding is written in the turn's own commit (``in_commit``), so a launch whose turn failed or was
stopped leaves no conversation half-tied to a breakdown, and the next turn finds the link the canvas
reads. The conversation's place in the sidebar — nested under the breakdown's home — is core's parent
link (ADR 0261), which the canvas sets when it opens the child conversation.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rb2.ext import TurnHooks

from .capability import launched_section
from .store import bind_deep_dive_in

if TYPE_CHECKING:
    from rb2.db import WriteView
    from rb2.ext import TurnContext


class BreakdownHooks(TurnHooks):
    def in_commit(self, ctx: TurnContext, txn: WriteView, turn_index: int) -> None:
        principal = ctx.principal
        if principal is None or not principal.user_id or principal.is_service_account:
            return
        if (section_id := launched_section(ctx)) is None:
            return
        bind_deep_dive_in(txn, ctx.tenant_id, principal.user_id, ctx.conversation_id, section_id)
