"""The turn-hooks seam: an extension's hooks into the turn lifecycle.

Everything else an extension contributes is declarative (:mod:`rb2.core.extension`); this is
the one deep seam into the turn. Hooks run in the **agent's declared extension order**
(ADR 0038: ``init_agent(extensions=[...], rest=...)``; alphabetical by id for an agent that
declares nothing) — every phase forward, ``turn_scope`` exited in reverse. An extension must not
depend on running before another: the phase boundaries are the guarantees, the order is the app
author's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rb2.db import Database, WriteView

    from .adapter import TurnContext


class TurnHooks:
    """Hooks into the turn lifecycle. Subclass and override what the extension needs; every
    default is a no-op, so an extension pays only for the phases it uses.

    Contract per phase (the guarantees each override may rely on):

    - ``before_turn`` — awaited on the stream path after the run is authorized, before the agent
      streams. Receives the app's :class:`rb2.db.Database` for its own short reads/writes. May
      stash per-turn state on ``ctx.extras[<extension id>]``. A raised exception is logged and
      swallowed: pre-turn enrichment must never fail the turn.
    - ``in_commit`` — called synchronously INSIDE the turn's persist transaction (a worker
      thread), after the core rows are written, before commit. Receives the open
      :class:`rb2.db.WriteView`, re-scoped to this extension's module id — it reads anything
      and writes only its own tables. Same atomicity as the turn: raising aborts the whole
      turn's persistence — only raise to refuse the turn. NEVER stash the view or await while
      inside it — and, because the sync signature cannot stop it, never make a **blocking** call
      either (HTTP, subprocess, sleep): the hook runs inside redb's one exclusive writer, so
      anything slow here stalls every other conversation's persistence process-wide. Classify or
      fetch in ``before_turn``/``after_commit`` and write the result here. A hook that overruns
      ``runtime.IN_COMMIT_BUDGET_S`` is logged *by extension id* — the hook is never interrupted, but
      the stall stops being anonymous, which it is at the database layer. Guarded by
      ``tests/test_write_discipline.py``.
    - ``after_commit`` — awaited post-commit for committed, non-cancelled, non-errored turns;
      ``emit(event)`` appends AG-UI events to the response while anyone still reads it. Part of the
      turn's commit, so it runs even when the consumer left after the reply (ADR 0164). Runs under
      the app's epilogue budget; best-effort (exceptions logged and swallowed).
    - ``augment_conversation_list`` / ``augment_conversation`` — awaited on the conversation read
      paths with the :class:`rb2.db.Database`; both return the (possibly modified) payload.
      A read has no agent, so these run for every installed extension in id order.
      ``augment_conversation_list`` may also add ``payload["sections"]`` (ADR 0183): a list of
      ``{"id", "title", "conversations", "actions"?, "delete_hint"?, "placement"?, "collapsible"?,
      "collapsed"?, "searchable"?}`` — a named group the sidebar renders after the owned list (``placement:
      "after_owned"``, the default) or after those (``"after_shared"``); "shared with you" is a block
      of its own below the list (ADR 0216). Its
      ``conversations`` rows have core's row shape and are **moved**, not copied: remove them from
      ``payload["conversations"]`` so no row shows twice. Whichever side of ``shares`` the hook runs
      on, owned rows get their reach stamped, in the list and in sections alike. ``actions`` narrows
      what the sidebar offers on the section's owned rows (any of ``"delete"``, ``"rename"``,
      ``"share"``; default ``["delete"]``); a row shared with the caller stays a shared row, with no
      management actions. ``delete_hint`` is extra text in the delete confirmation.
      ``collapsible: true`` turns the heading into a disclosure; ``collapsed: true`` is its initial
      state (both default false) — the reader's own choice is remembered per section ``id``, so pick
      one no other extension would, and it wins; the section opens while the open conversation is
      inside it. ``searchable: true`` lets conversation search reach the section's rows, by title
      and by content; absent or false, they are on the sidebar but not searched. Append to an
      existing ``payload.get("sections", [])`` rather than replacing it.
    """

    def turn_scope(self, ctx: TurnContext) -> AbstractContextManager[None]:
        """A context manager entered around the adapter stream (observability spans etc.).
        Entered in the agent's extension order, exited in reverse; ``ctx`` outputs (usage, model) are
        filled by exit time. Stash per-turn handles on ``ctx.extras[<extension id>]``."""
        return nullcontext()

    def on_turn_error(self, ctx: TurnContext, exc: BaseException) -> None:
        """Called when the agent run raises (before the RUN_ERROR event is emitted).
        Best-effort: exceptions are logged and swallowed."""
        return None

    def on_turn_abandoned(self, ctx: TurnContext) -> None:
        """Called once for a turn whose ``before_turn`` hooks ran but which will not reach
        ``after_commit`` — stopped before its reply was delivered (ADR 0013), errored, refused at
        persist, or failed in its commit (ADR 0164) — so work a hook started for it can stop. For a
        turn stopped mid-reply it runs while the turn's model-call sink is still bound, so calls
        recorded then bill the turn (ADR 0163). Best-effort: exceptions are logged and swallowed."""
        return None

    async def before_turn(self, ctx: TurnContext, db: Database) -> None:
        return None

    def in_commit(self, ctx: TurnContext, txn: WriteView, turn_index: int) -> None:
        return None

    async def after_commit(self, ctx: TurnContext, turn_index: int, emit: Callable[[Any], Awaitable[None]]) -> None:
        return None

    async def augment_conversation_list(self, principal: Any, db: Database, payload: dict) -> dict:
        return payload

    async def augment_conversation(self, principal: Any, db: Database, payload: dict) -> dict:
        return payload
