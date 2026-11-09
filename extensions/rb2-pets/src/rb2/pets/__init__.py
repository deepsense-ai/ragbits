"""Animated pets: one shared collection, server-owned unlocks, and a web surface."""

from collections.abc import Mapping, Sequence
from pathlib import Path

from rb2.db import Database, WriteView
from rb2.ext import WEB_CHANNEL_ID, Data, Erasure, Extension, Server, Turn, TurnContext, TurnHooks, WebSurface
from rb2.ext.record import CONVERSATIONS

from .catalog import PETS, Achievement, Pet, checked, collection
from .router import LegacyVisibility, router
from .store import SCHEMA, PetStore, erase_conversation, erase_tenant


class PetHooks(TurnHooks):
    def __init__(
        self,
        legacy_visibility: LegacyVisibility | None = None,
        achievements: Mapping[str, Achievement] | None = None,
        pets: Sequence[Pet] = PETS,
    ) -> None:
        self.legacy_visibility = legacy_visibility
        self.pets = tuple(pets)
        self.achievements = dict(achievements or {})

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
            achieved = [
                pet_id
                for pet_id, achievement in self.achievements.items()
                if achievement.met(ctx.user_text, ctx.tool_names)
            ]
            PetStore.completed_in(
                txn, principal.tenant_key, principal.user_id, ctx.conversation_id, turn_index, achieved, self.pets
            )


def extension(
    *,
    legacy_visibility: LegacyVisibility | None = None,
    achievements: Mapping[str, Achievement] | None = None,
    pets: Sequence[Pet] = (),
    workspace_entry: bool = True,
) -> Extension:
    """The pets extension. ``pets`` are the application's own, after Ragbits's (each needs its frames
    in the web catalog, ``addPets``). ``achievements`` maps a pet id to how this application lets
    people earn it in a turn; a pet with no rule at all is unlocked by an admin grant.
    ``workspace_entry=False`` drops the Pets entry and its collection dialog, for an application
    that offers the collection itself; the pets still visit (ADR 0248)."""
    catalog = collection(pets)
    rules = checked(achievements or {}, catalog)
    return Extension(
        "pets",
        turn=Turn(hooks=PetHooks(legacy_visibility, rules, catalog)),
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(
            routers=[router(legacy_visibility, rules, catalog)],
            config=lambda: {"default": "rabbit", "workspace_entry": bool(workspace_entry)},
        ),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = ["Achievement", "Pet", "PetStore", "extension"]
