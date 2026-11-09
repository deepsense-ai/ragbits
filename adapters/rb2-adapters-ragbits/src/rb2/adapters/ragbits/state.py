"""Per-conversation ``ChatContext.state`` for mounted ragbits v1 chat interfaces — a serve extension.

A v1 ``ChatInterface`` carries its own conversation state: it receives ``context.state`` on every
turn and updates it by yielding a ``StateUpdateResponse``. In v1 that state lives on the *client*,
which echoes it back with each request; here the server owns the conversation, so the state has to
live server-side too.

It cannot ride the memory journal: that stores one JSON **array** per conversation (chunks are
concatenated on read — ``rb2.history.memory_journal``), which is exactly the v1 ``ChatFormat``
and has no room for a side-car object. So this extension owns one small table under its own module
namespace, the sanctioned way for a feature to keep its own rows (ADR 0014):

- ``before_turn`` loads the state onto ``ctx.extras["ragbits_chat"]`` for the adapter to read;
- the adapter writes back whatever the interface's last ``StateUpdateResponse`` carried;
- ``in_commit`` persists it **inside the turn's own transaction**, so state and history commit
  together — a turn whose persistence is refused cannot leave the state ahead of the history.

Installing ``rb2-adapters-ragbits`` turns this on. It is inert for every other framework: no
adapter but the ChatInterface one ever writes ``new_state``, so the hooks do nothing.
"""

from __future__ import annotations

import logging
from typing import Any

from rb2.adapter import now_utc
from rb2.db import Database, ModuleHandle, Schema, WriteView
from rb2.ext import Data, Erasure, Extension, Server, Turn, TurnHooks

logger = logging.getLogger("serve")

#: The extension id — also its database module id and its ``ctx.extras`` key.
EXTENSION_ID = "ragbits_chat"

_MODULE = ModuleHandle(EXTENSION_ID)

# -> {state: dict, updated_at}
STATE = _MODULE.table("conversation_state", key=("tenant_id", "conversation_id"))

SCHEMA = Schema(version=1, tables=[STATE])


def load_state(view: Any, tenant_id: str, conversation_id: str) -> dict[str, Any]:
    """The conversation's stored v1 state, or ``{}`` when it has none yet."""
    row = view.get(STATE, (tenant_id, conversation_id))
    return dict(row["state"]) if row and isinstance(row.get("state"), dict) else {}


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """``Erasure.conversation``: the state is conversation content (a v1 app puts user data in it), so erasing
    the conversation erases it outright."""
    return {STATE.name: view.delete_prefix(STATE, tenant_id, conversation_id)}


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """``Erasure.tenant``: every conversation's state in one tenant — the table is led by tenant,
    so one prefix sweep."""
    return {STATE.name: view.delete_prefix(STATE, tenant_id)}


class _StateHooks(TurnHooks):
    """Loads the state before the turn and commits it with the turn.

    ``enabled`` starts True and is only ever turned *off*, by :func:`_configure`, once the app has
    proved it serves no ChatInterface — a read per turn is cheap but not free, and this extension
    ships inside an adapter distribution every ragbits app depends on. Defaulting to on means an app
    built without a ``RagbitsApp`` (where ``configure`` never runs) is correct rather than fast.
    """

    def __init__(self) -> None:
        self.enabled = True

    async def before_turn(self, ctx: Any, db: Database) -> None:
        if not self.enabled:
            return
        state = await db.aread(lambda view: load_state(view, ctx.tenant_id, ctx.conversation_id))
        ctx.extras[EXTENSION_ID] = {"state": state}

    def in_commit(self, ctx: Any, txn: WriteView, turn_index: int) -> None:
        scratch = ctx.extras.get(EXTENSION_ID)
        if not isinstance(scratch, dict) or "new_state" not in scratch:
            return  # no ChatInterface ran this turn, or it never updated its state
        txn.put(
            STATE,
            (ctx.tenant_id, ctx.conversation_id),
            {"state": scratch["new_state"], "updated_at": now_utc()},
        )

    async def after_commit(self, ctx: Any, turn_index: int, emit: Any) -> None:
        """Run the interface's own ``history_persistence`` strategy, if it has one.

        v1 calls ``save_interaction`` in a ``finally`` around every turn, so an app can feed a
        warehouse or an analytics sink from its chat. ragbits owns conversation persistence, so that
        strategy cannot be a second source of truth — but it is a perfectly good **export**, and
        running it here means it sees only turns that actually committed, which is stronger than
        what v1 itself guarantees.

        Best-effort by contract: this phase's exceptions are logged and swallowed, so a warehouse
        being down cannot fail a conversation that is already stored.
        """
        export = (ctx.extras.get(EXTENSION_ID) or {}).get("export")
        if not export:
            return
        strategy = export["strategy"]
        await strategy.save_interaction(
            message=export["message"],
            response=export["response"],
            extra_responses=export["extra_responses"],
            context=export["context"],
            timestamp=export["timestamp"],
        )


def extension() -> Extension:
    hooks = _StateHooks()

    def _configure(app: Any) -> None:
        hooks.enabled = any(reg.framework == "ragbits_chat" for reg in app.agents().values())

    return Extension(
        EXTENSION_ID,
        turn=Turn(hooks=hooks),
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(configure=_configure),
    )
