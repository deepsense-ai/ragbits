"""Animated pets: one shared collection, server-owned unlocks, and a web surface."""

from pathlib import Path

from rb2.core.adapter import TurnContext
from rb2.core.extension import Extension
from rb2.core.hooks import TurnHooks
from rb2.db import Database
from rb2.web.surface import WebSurface
from rb2.ext.record import CONVERSATIONS

from .router import LegacyVisibility, router
from .store import SCHEMA, PetStore, erase_conversation


class PetHooks(TurnHooks):
    def __init__(self, legacy_visibility: LegacyVisibility | None = None) -> None:
        self.legacy_visibility = legacy_visibility

    async def before_turn(self, ctx: TurnContext, db: Database) -> None:
        ctx.extras["pets"] = db
        principal = ctx.principal
        if self.legacy_visibility and principal and principal.user_id and not principal.is_service_account:
            await PetStore(db).initialize_visibility(
                principal.tenant_key, principal.user_id, await self.legacy_visibility(db, principal)
            )

    def in_commit(self, ctx: TurnContext, txn: WriteView, turn_index: int) -> None:
        """Count successful turns atomically with the turn's own commit."""
        conversation = txn.get(CONVERSATIONS, (ctx.tenant_id, ctx.conversation_id))
        if conversation is None or conversation.get("status") != "active":
            return
        principal = ctx.principal
        if principal and principal.user_id and not principal.is_service_account and ctx.user_text is not None:
            PetStore.completed_in(txn, principal.tenant_key, principal.user_id, ctx.conversation_id, turn_index)


def extension(*, legacy_visibility: LegacyVisibility | None = None) -> Extension:
    return Extension(
        id="pets",
        schema=SCHEMA,
        on_erase=erase_conversation,
        routers=[router(legacy_visibility)],
        hooks=PetHooks(legacy_visibility),
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
        config=lambda: {"default": "rabbit"},
    )


__all__ = ["PetStore", "extension"]
