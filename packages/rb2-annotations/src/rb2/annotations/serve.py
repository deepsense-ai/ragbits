"""Write-time annotation as a ragbits serve extension.

This module is the ONE place the distribution touches ragbits itself; everything else in
``rb2.annotations`` is a dependency-free contract another host can install alone. It is
imported only from a ragbits app — which is exactly the situation where ``ragbits`` is present::

    from rb2.annotations import Annotator
    from rb2.annotations.serve import annotations

    app.use(annotations(
        topic=Annotator(labels=("billing", "other"), classify=classify_topic),
        sensitive=Annotator(labels=("sensitive", "other"), classify=..., phase="before"),
    ))

The extension rides the generic :class:`~rb2.core.extension.TurnHooks` phases; core knows
nothing about annotation anymore:

- ``before_turn`` — ``phase="before"`` annotators classify the user's message pre-response;
  results land on ``ctx.before_annotations``, which the agent reads as
  ``UserContext.annotations`` to shape its reply. Best-effort (core swallows a raise).
- ``in_commit`` — the already-classified before-labels are written INSIDE the turn's persist
  transaction, so they commit atomically with the turn they describe — including a turn that
  errored (a ``sensitive`` flag on the user's message must not vanish with a failed reply).
- ``after_commit`` — the after phase, classifying the whole conversation. Inline (awaited on
  the stream, under the app's epilogue budget) when the epilogue opted into
  ``classify_inline`` — the labels are handed to epilogue producers via
  ``ctx.extras["annotations"]`` — otherwise fire-and-forget off the request path, tracked in
  ``app.state.background_tasks`` so shutdown gives it a bounded grace.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from functools import partial
from typing import TYPE_CHECKING, Any

from rb2.core.events import user_messages_from_log, user_messages_from_run_input
from rb2.core.extension import Extension
from rb2.core.hooks import TurnHooks
from rb2.core.store import AguiStore

from . import (
    Annotator,
    TurnText,
    annotate_turn,
    classify_annotations,
    merge_annotations,
    normalize_stored_annotations,
)

if TYPE_CHECKING:
    from rb2.core.adapter import TurnContext
    from rb2.db import Database, WriteView

logger = logging.getLogger("annotations")

#: The extension id — also the ``ctx.extras`` key the after phase hands its results to the
#: epilogue under (``{"applied": {dimension: [label, ...]}, "previous": ... | None}``).
EXTENSION_ID = "annotations"


class _AnnotationHooks(TurnHooks):
    def __init__(self, annotators: dict[str, Annotator]) -> None:
        self._annotators = annotators
        self._app: Any = None  # the FastAPI app, captured by the extension lifespan
        self._hint_logged = False

    @asynccontextmanager
    async def lifespan(self, app: Any):
        # Nothing to run — the lifespan exists to capture the app, whose state carries the
        # database, the epilogue configuration, and the background-task registry.
        self._app = app
        yield

    async def before_turn(self, ctx: TurnContext, db: Database) -> None:
        before = {name: a for name, a in self._annotators.items() if a.phase == "before"}
        if not before or not ctx.user_text:
            return
        text = TurnText(
            user_text=ctx.user_text,
            assistant_text="",
            conversation=user_messages_from_run_input(ctx.run_input),
        )
        # classify_annotations runs sync classifiers in a worker thread itself, so a blocking
        # LLM call never stalls the event loop; awaited here so a disconnect cancels mid-flight.
        ctx.before_annotations = await classify_annotations(before, text, "before", conversation_id=ctx.conversation_id)

    def in_commit(self, ctx: TurnContext, txn: WriteView, turn_index: int) -> None:
        # Atomic with the turn: the same transaction that lands the events lands the labels the
        # agent already read. The after phase re-merges them idempotently for active turns; for
        # an errored turn this write is the only one, which is the point.
        #
        # The labels live in `core/conversations`.metadata — core's row, written through core's
        # own store method (which owns the merge + gravestone rule), so the turn transaction is
        # re-scoped back to the core namespace and stashed as the store's ambient transaction
        # (the same mechanism `store.turn()` uses inside `_persist_turn`). Never opens its own
        # write transaction here — that would deadlock against the open turn writer.
        if not ctx.before_annotations:
            return
        from rb2.history.tables import CORE

        store = AguiStore(self._app.state.db)
        store._txn = txn.scoped(CORE.module_id)  # noqa: SLF001 — deliberate ambient-txn binding
        try:
            store.store_annotations(
                ctx.tenant_id, ctx.conversation_id, turn_index, ctx.before_annotations, merge=merge_annotations
            )
        finally:
            store._txn = None  # noqa: SLF001

    async def after_commit(self, ctx: TurnContext, turn_index: int, emit: Any) -> None:
        if not self._annotators:
            return
        state = self._app.state
        # Inline classification is an explicit opt-in on `set_epilogue` (@nb/adr/0019 amended),
        # NOT implied by registering an epilogue: a follow-up that never reads labels must not
        # silently move annotation onto the stream-holding path (@nb/adr/0018 #2).
        if state.epilogue and state.epilogue_classify_inline:
            previous_raw, applied = await self._annotate_turn(ctx, turn_index)
            ctx.extras[EXTENSION_ID] = {
                "applied": applied,
                "previous": normalize_stored_annotations(previous_raw) if previous_raw else None,
            }
            return
        if state.epilogue and not self._hint_logged:
            # Producers will see `annotations={}` because classify_inline is off. The framework
            # can't tell a label-reading producer from one that ignores labels, so nudge once —
            # harmless to ignore if no producer renders labels.
            self._hint_logged = True
            logger.warning(
                "epilogue producers received no labels because annotators are configured "
                "but classify_inline is off; pass set_epilogue(..., classify_inline=True) "
                "if a producer renders labels (e.g. annotations_card), else ignore this"
            )
        # Off the request path as a fire-and-forget task (the response finishes without waiting
        # on classifier latency), tracked so shutdown can grace-then-cancel it.
        task = asyncio.create_task(self._run_annotation(ctx, turn_index))
        state.background_tasks.add(task)
        task.add_done_callback(state.background_tasks.discard)

    async def _annotate_turn(self, ctx: TurnContext, turn_index: int) -> tuple[dict | None, dict[str, list[str]]]:
        """The host side of the annotation seam: assemble the classifiers' text and inject this
        repo's storage, while :func:`annotate_turn` owns the contract. Returns ``(previous,
        applied)`` — the conversation's raw stored annotations *before* this turn (for epilogue
        producers that diff against it) and this turn's applied labels.

        Annotates the WHOLE conversation each turn: loads the full event log (the turn's events
        are committed before this runs) and hands classifiers the user-message transcript.
        ``annotate_turn`` classifies the ``after``-phase annotators (awaited on the loop —
        cancellable), merges the ``before``-phase labels already classified pre-response, and
        hands the union to the injected store, which writes it in its own short transaction
        (race-free under the database's exclusive writer)."""
        store = AguiStore(self._app.state.db)
        previous = await asyncio.to_thread(store.get_annotations, ctx.tenant_id, ctx.conversation_id)
        conversation = user_messages_from_log(await store.aload_events(ctx.tenant_id, ctx.conversation_id))
        text = TurnText(
            user_text=ctx.user_text,
            assistant_text=ctx.assistant_text or "",
            conversation=conversation,
        )
        applied = await annotate_turn(
            self._annotators,
            text,
            conversation_id=ctx.conversation_id,
            turn_index=turn_index,
            store=partial(store.astore_annotations, ctx.tenant_id, merge=merge_annotations),
            precomputed=ctx.before_annotations,
        )
        return previous, applied

    async def _run_annotation(self, ctx: TurnContext, turn_index: int) -> None:
        """Best-effort wrapper for the off-path case: every failure is logged and swallowed so a
        broken classifier — or a transient storage error — can never surface past this
        fire-and-forget task."""
        try:
            await self._annotate_turn(ctx, turn_index)
        except Exception:
            logger.exception("annotation task failed (conversation=%s)", ctx.conversation_id)


def annotations(**annotators: Annotator) -> Extension:
    """The write-time annotation extension, configured with the app's dimensions::

        app.use(annotations(topic=Annotator(...), language=Annotator(...)))

    Values must be :class:`Annotator` instances — a bare classify callable is a natural mistake
    with this ``**kwargs`` API, so reject it here at registration rather than letting the
    per-turn path trip over ``.phase``/``.mode`` far from the cause. No annotators means a
    no-op extension (every hook returns immediately)."""
    for name, annotator in annotators.items():
        if not isinstance(annotator, Annotator):
            raise TypeError(f"annotator {name!r} must be an annotations.Annotator, got {type(annotator).__name__}")
    hooks = _AnnotationHooks(dict(annotators))
    return Extension(id=EXTENSION_ID, hooks=hooks, lifespan=hooks.lifespan)
