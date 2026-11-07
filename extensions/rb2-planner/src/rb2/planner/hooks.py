"""The planner's turn hooks: a ``/workstream <id>`` turn binds its conversation to the workstream.

The binding is written in the turn's own commit (``in_commit``), so a launch whose turn failed or was
stopped leaves no conversation half-tied to a plan, and the next turn finds the link the canvas reads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rb2.core.hooks import TurnHooks

from .capability import launched_workstream
from .store import bind_workstream_in

if TYPE_CHECKING:
    from rb2.core.adapter import TurnContext
    from rb2.db import WriteView


class PlannerHooks(TurnHooks):
    def in_commit(self, ctx: TurnContext, txn: WriteView, turn_index: int) -> None:
        principal = ctx.principal
        if principal is None or not principal.user_id or principal.is_service_account:
            return
        if (workstream_id := launched_workstream(ctx.user_text)) is None:
            return
        bind_workstream_in(txn, ctx.tenant_id, principal.user_id, ctx.conversation_id, workstream_id)
