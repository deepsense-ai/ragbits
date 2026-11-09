"""redb store for a user's settings answers. This extension owns ``settings/user_settings``.

Keyed by **(tenant_id, user_id)** — a preference, not conversation content. That is the whole
storage decision: ragbits v1 round-tripped these values through the client on every request, so the
client's browser was their scope and v1 never had to name one. Server-side state has to, and per
user is what matches v1's behaviour — the same answers apply to every conversation.

The consequence worth stating: there is deliberately **no** ``on_erase`` hook. Erasing a
conversation must not silently reset a user's preferences; they were never part of that
conversation's content. (Contrast ``rb2-feedback``, whose rows *are* conversation content and go
with the replay they rated.) A *tenant* erase is different — the preferences are the tenant's, so
``erase_tenant`` sweeps them.
"""

from __future__ import annotations

from typing import Any

from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView
from rb2.ext.record import now_utc
from rb2.ext.turn import SETTINGS_EXTRA_KEY

#: The extension id — durable, spelled once (ADR 0020): core names it (the ``ctx.extras`` key
#: ``settings_for`` reads), and the entry point, ``Extension.id`` and the storage module handle
#: all read it from here.
EXTENSION_ID = SETTINGS_EXTRA_KEY
SETTINGS_MODULE = ModuleHandle(EXTENSION_ID)

# -> {values, updated_at}
SETTINGS = SETTINGS_MODULE.table("user_settings", key=("tenant_id", "user_id"))

SCHEMA = Schema(version=1, tables=[SETTINGS])


def load_values(view: ReadView, tenant_id: str, user_id: str) -> dict[str, Any]:
    """This user's stored answers, or ``{}`` when they have never saved any."""
    row = view.get(SETTINGS, (tenant_id, user_id))
    values = row.get("values") if row else None
    return dict(values) if isinstance(values, dict) else {}


def save_values(txn: WriteView, tenant_id: str, user_id: str, values: dict[str, Any]) -> None:
    """Replace this user's answers wholesale.

    Whole-document replace rather than a merge: the panel always submits the complete form, and a
    merge would make a cleared field indistinguishable from an omitted one — there would then be no
    way to unset anything.
    """
    txn.put(SETTINGS, (tenant_id, user_id), {"values": dict(values), "updated_at": now_utc()})


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every user's answers in one tenant. The table is
    led by tenant, so one prefix sweep."""
    return {SETTINGS.name: view.delete_prefix(SETTINGS, tenant_id)}


class SettingsStore:
    """Takes the app's :class:`rb2.db.Database`; the ``a*`` methods are the async surface the
    routes and the turn hook use."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def aload(self, tenant_id: str, user_id: str) -> dict[str, Any]:
        return await self.db.aread(lambda view: load_values(view, tenant_id, user_id))

    async def asave(self, tenant_id: str, user_id: str, values: dict[str, Any]) -> None:
        """Save this user's answers. The write names its tenant (ADR 0033) — a settings row is
        the user's, per tenant, and never a conversation's, so no ``conversation_id`` is named."""
        await self.db.awrite(
            lambda txn: save_values(txn, tenant_id, user_id, values),
            SETTINGS.module_id,
            replicate=Context(tenant_id),
        )

    async def apatch(self, tenant_id: str, user_id: str, values: dict[str, Any]) -> None:
        """Merge validated fields atomically so independent settings panels cannot erase each other."""

        def merge(txn: WriteView) -> None:
            save_values(txn, tenant_id, user_id, {**load_values(txn, tenant_id, user_id), **values})

        await self.db.awrite(merge, SETTINGS.module_id, replicate=Context(tenant_id))
