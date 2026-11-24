"""Write-time annotation as a ragbits serve extension.

The ``rb2-annotations`` distribution carries this extension and its read API (ADR 0260). The
``rb2.annotations`` contract module retains its standard-library-only implementation::

    from rb2.annotations import Annotator
    from rb2.annotations.serve import annotations

    app.use(annotations(
        topic=Annotator(labels=("billing", "other"), classify=classify_topic),
        sensitive=Annotator(labels=("sensitive", "other"), classify=..., phase="before"),
    ))

**Installed means on, and inert until dimensions exist.** The extension is discovered by its
``rb2.extensions`` entry point like every other one; with no dimensions registered every hook
returns immediately — no classifier call, no label, an unchanged persist path. ``app.use`` above is
how an app declares dimensions *in code*; a :class:`DimensionProvider` also carries dimensions
configured elsewhere and swapped in while the process runs (the launcher-hosted record). A
dimension declared in code always wins a name clash — code is the contract the agent function was
written against, and a configured one must not silently replace it.

**One turn, one taxonomy.** ``before_turn`` takes a snapshot of the dimension set and stashes it on
the turn; the after phase reads that stash, never the live provider. A configuration change that
lands mid-turn therefore takes effect on the next turn, never between a turn's two writes.

The extension rides the generic :class:`~rb2.core.extension.TurnHooks` phases; core knows
nothing about annotation anymore:

- ``before_turn`` — ``phase="before"`` annotators classify the user's message pre-response;
  results are stashed in the extension's ``ctx.extras`` scratch, and the capability provider
  (``_AnnotationsCapability``) hands the agent their **labels** as a content-free
  ``ContextBlock(kind="annotations.before")`` (ADR 0038) — read with :func:`before_labels`
  to shape the reply. Best-effort (core swallows a raise).
- ``in_commit`` — the already-classified before-labels are written INSIDE the turn's persist
  transaction, so they commit atomically with the turn they describe — including a turn that
  errored (a ``sensitive`` flag on the user's message must not vanish with a failed reply).
- ``after_commit`` — the after phase, classifying the whole conversation. Inline (awaited on
  the stream, under the app's epilogue budget) when an epilogue is registered and
  ``annotations(classify_inline=True)`` asked for it — or, when the factory leaves it unset, the
  epilogue's own ``set_epilogue(classify_inline=...)`` did (ADR 0258); the labels are handed to
  epilogue producers via ``ctx.extras["annotations"]`` — otherwise fire-and-forget off the request
  path, tracked in the server's background tasks so shutdown gives it a bounded grace.

The lifespan yields the live :class:`DimensionProvider` as the extension's state (ADR 0256).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from rb2.ext import (
    Capability,
    Console,
    ConsolePermission,
    ContextBlock,
    Extension,
    Server,
    ServerContext,
    Turn,
    TurnHooks,
    current_capabilities,
)
from rb2.ext.config import (
    annotations_classify_timeout_s,
    annotations_refresh_interval_s,
    launcher_target,
    pydantic_ai_model,
)
from rb2.ext.record import AguiStore, user_messages_from_log, user_messages_from_run_input

from . import (
    Annotator,
    AppliedAnnotation,
    TurnText,
    annotate_turn,
    classify_annotations,
    merge_annotations,
    normalize_stored_annotations,
)
from .llm import AnnotationsDocument, ClassifierProbe, build_all
from .poller import DimensionPoller
from .readiness import NOT_CLASSIFYING, EffectiveDimension, Labelled, Trouble, readiness

if TYPE_CHECKING:
    from rb2.db import Database, WriteView
    from rb2.ext import TurnContext

logger = logging.getLogger("annotations")

#: The extension id — durable, spelled once, and **owned here** (ADR 0020: an extension names
#: itself, core names the slots it reads). It is also this extension's ``ctx.extras`` scratch key,
#: and the key the after phase hands its results to the epilogue under (``{"applied": {dimension:
#: [label, ...]}, "previous": ... | None}``) — core spells that slot as
#: ``rb2.core.epilogue.ANNOTATIONS_EXTRA_KEY``. The two must be equal, which
#: ``test_extension_owns_its_id_and_core_names_the_same_slot`` pins — rather than an import binding
#: one to the other, which would make core the owner of an extension's identity.
EXTENSION_ID = "annotations"


#: The kind of the context block the before-phase labels ride the model on.
BEFORE_BLOCK = "annotations.before"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _before(ctx: TurnContext) -> dict[str, AppliedAnnotation]:
    """This turn's ``before``-phase results, stashed in the extension's own ``extras`` scratch —
    private between its hooks and its capability provider, never read by core."""
    return ctx.extras.get(EXTENSION_ID, {}).get("before") or {}


def _render_before(labels: dict[str, list[str]]) -> str:
    """The labels as a line the model can read, primary label first, dimensions in name order."""
    if not labels:
        return ""
    parts = [f"{name}: {', '.join(values)}" for name, values in sorted(labels.items()) if values]
    return "Classification of the user's message — " + "; ".join(parts) + "." if parts else ""


def before_labels() -> dict[str, list[str]]:
    """This turn's ``before``-phase labels (``{name: [labels]}``, primary first), for agent code.

    Reads the ``annotations.before`` block off ``rb2.current_capabilities()`` — so an agent
    function that wants to *act* on a label (fan out on ``intent``, append a suggestion on
    ``shift``) reads the same data the class adapters render into the prompt. Content-free by
    construction: only labels, never the text they were classified from. ``{}`` when no ``before``
    annotators are configured, the classifier failed, or outside a served turn.
    """
    block = current_capabilities().block(BEFORE_BLOCK)
    return dict(block.data) if block is not None else {}


#: How many conversation rows the status route reads to answer "is anything labelled yet". A bound,
#: not a sample: the route runs on every console page load and must cost the same on a database of a
#: million conversations as on one of ten. The first labelled row ends the scan early.
LABELLED_SCAN_LIMIT = 500


def labelled_conversations(db: Database, *, limit: int = LABELLED_SCAN_LIMIT) -> Labelled:
    """Whether any live conversation carries a stored label, read from at most ``limit`` rows.

    Content-free by construction — the answer is a boolean and a count. Synchronous (one read
    snapshot, no write); the route runs it in a worker thread. Erased gravestones are skipped: their
    labels are kept by retention but they are not data an operator can drill into.
    """
    from rb2.ext.record import CONVERSATIONS  # noqa: PLC0415 — core's table, read only here

    with db.read() as view:
        rows = view.prefix(CONVERSATIONS, limit=limit + 1)
    complete = len(rows) <= limit
    for _key, row in rows[:limit]:
        if row.get("status") == "deleted":
            continue
        stored = (row.get("metadata") or {}).get("annotations") or {}
        if any(isinstance(record, dict) and (record.get("main") or record.get("seen")) for record in stored.values()):
            return Labelled(found=True, scanned=min(len(rows), limit), complete=complete)
    return Labelled(found=False, scanned=min(len(rows), limit), complete=complete)


class _AnnotationsCapability:
    """The agent-space part: the before-phase labels as one content-free context block.

    Rides ahead of this turn's user message (``placement="turn"``): the labels describe *this*
    message, not the conversation, so a system-prompt paragraph would be the wrong place.
    """

    async def for_turn(self, ctx: TurnContext, db: Database) -> Capability:
        applied = _before(ctx)
        if not applied:
            return Capability()
        # Only the labels of each result — never the payload/text — so the model and the agent
        # get a content-free {name: [labels]} view (an AppliedAnnotation carries `.labels`).
        labels = {name: list(result.labels) for name, result in applied.items()}
        block = ContextBlock(kind=BEFORE_BLOCK, data=labels, render=_render_before, placement="turn")
        return Capability(context=[block])


class DimensionProvider:
    """The dimension set the hooks classify with, from its two sources.

    ``declared`` is what the app registered in code (``app.use(annotations(...))``) and is fixed for
    the life of the process. ``configured`` is what an operator declared elsewhere — the
    launcher-hosted record — and is replaced wholesale by :meth:`apply` while the process runs.

    A name in both belongs to ``declared``: the agent function may read a code-declared dimension's
    labels through :func:`before_labels`, so letting a configured one take the name would change
    what that code sees without touching the code. The clash is logged once per name — repeating it
    every turn would bury the log without telling anyone anything new.
    """

    def __init__(self, declared: dict[str, Annotator] | None = None) -> None:
        self.declared: dict[str, Annotator] = dict(declared or {})
        self._configured: dict[str, Annotator] = {}
        self._snapshot: Mapping[str, Annotator] = MappingProxyType({})
        self._shadowed: set[str] = set()
        #: The document last applied, as an operator would recognize it. Kept because
        #: `apply_document` is the only place that sees both the record and what was built from it,
        #: and because "which revision is this instance actually running" is the first thing anyone
        #: asks after saving in a console — a question nothing could answer before.
        self._revision: int = 0
        self._updated_at: str = ""
        self._applied_at: str = ""
        self._probes: dict[str, ClassifierProbe] = {}
        #: The configured dimensions switched off in the applied document, and every configured
        #: dimension's taxonomy version — including one that could not be built, which has no
        #: annotator to read a version off but still needs one on the line that says it is failing.
        self._disabled: list[str] = []
        self._versions: dict[str, str] = {}
        self._rebuild()

    def apply(self, configured: dict[str, Annotator]) -> None:
        """Replace the configured dimensions. Whole-set, not a merge: the record is the truth, so a
        dimension deleted there must disappear here rather than linger from an earlier fetch."""
        self._configured = dict(configured)
        self._rebuild()

    def apply_document(self, document: AnnotationsDocument) -> None:
        """Replace the configured dimensions from a record's document — the form they arrive in.

        The host's default model is resolved here rather than in :mod:`rb2.annotations.llm`, which
        stays free of any ``ragbits`` import: a spec that names no model gets whatever this deployment
        runs (``PYDANTIC_AI_MODEL``), so changing that default does not mean rewriting every
        dimension.
        """
        probes: dict[str, ClassifierProbe] = {}
        built = build_all(
            document,
            default_model=pydantic_ai_model(),
            timeout_s=annotations_classify_timeout_s(),
            probes=probes,
        )
        # Recorded before `apply`, so a reader of `status()` can never see a taxonomy applied under
        # a revision this provider has not yet admitted to running.
        self._revision = document.revision
        self._updated_at = document.updated_at
        self._applied_at = _now_iso()
        self._probes = probes
        self._disabled = sorted(spec.name for spec in document.dimensions if not spec.enabled)
        self._versions = {spec.name: spec.version for spec in document.dimensions}
        self.apply(built)

    def snapshot(self) -> Mapping[str, Annotator]:
        """The merged set as one immutable mapping — what a turn classifies with, start to finish.

        Read-only so a hook cannot mutate what another turn sees, and cheap: the merge happens on
        :meth:`apply`, not per turn.
        """
        return self._snapshot

    def effective(self) -> list[EffectiveDimension]:
        """Every dimension a turn classifies with now, and its **effective source**: ``declared``
        (the agent's code) or ``configured`` (the launcher's record). A name in both is declared —
        the precedence :meth:`_rebuild` applies. Content-free: names, versions, phases, label sets."""
        return [
            EffectiveDimension(
                name=name,
                source="declared" if name in self.declared else "configured",
                version=annotator.version,
                phase=annotator.phase,
                labels=tuple(annotator.labels),
            )
            for name, annotator in sorted(self._snapshot.items())
        ]

    def status(self, labelled: Labelled | None = None) -> dict[str, Any]:
        """What this instance is running, and what each configured dimension is observed to do.

        ``dimensions`` lists configured dimensions only, as it always has: the declared ones are the
        agent's own code, which an operator cannot act on from a console. ``effective`` is the other
        view — every dimension a turn classifies with, declared ones included, each with its source
        and taxonomy version — and ``disabled`` names the configured ones switched off. ``insights``
        is the readiness block of the Insights contract (``ragbits.insights.v1`` §4), decided by
        :func:`rb2.annotations.readiness.readiness`; ``labelled`` is what the route read from the
        database, ``None`` when it could not ask.

        A dimension the record names but this instance never built has no entry in `snapshot()`, so
        the list is driven by the probes (one per *enabled* dimension of the document, built or not)
        rather than by what survived. `shadowed` is checked first: a configured dimension whose name
        lost to code is ignored no matter how healthy its classifier is, and saying "running" for one
        would be the single most misleading thing this route could report.
        """
        dimensions = [
            {
                "name": name,
                "state": "shadowed" if name in self.declared else probe.state,
                "detail": (
                    "a dimension of this name is declared in the agent's code, which wins — "
                    "rename this one, or remove it from the code"
                    if name in self.declared
                    else probe.detail
                ),
                "last_ok": probe.last_ok,
            }
            for name, probe in sorted(self._probes.items())
        ]
        effective = self.effective()
        troubles = [
            Trouble(
                name=row["name"], version=self._versions.get(row["name"], "1"), state=row["state"], detail=row["detail"]
            )
            for row in dimensions
            if row["state"] in NOT_CLASSIFYING
        ]
        return {
            "revision": self._revision,
            "updated_at": self._updated_at,
            "applied_at": self._applied_at,
            "dimensions": dimensions,
            "disabled": list(self._disabled),
            "effective": [dimension.as_row() for dimension in effective],
            "insights": readiness(effective, troubles, disabled=self._disabled, labelled=labelled),
        }

    def _rebuild(self) -> None:
        merged = {**self._configured, **self.declared}
        for name in sorted(set(self._configured) & set(self.declared) - self._shadowed):
            self._shadowed.add(name)
            logger.warning(
                "dimension %r is declared in this app's code, so the configured one is ignored; "
                "rename the configured dimension or remove it from the code",
                name,
            )
        self._snapshot = MappingProxyType(merged)


class _AnnotationHooks(TurnHooks):
    def __init__(self, provider: DimensionProvider, *, classify_inline: bool | None = None) -> None:
        self.provider = provider
        #: The factory's own switch (ADR 0258); ``None`` defers to the epilogue's flag.
        self.classify_inline = classify_inline
        self._ctx: ServerContext | None = None  # the server's resources, captured by the lifespan
        # The dimension set the classify_inline hint was last logged for. Not a bare flag: a
        # deployment that gets its first dimension after boot deserves the hint too, and one whose
        # dimensions changed may have gained the first one a producer renders.
        self._hint_logged_for: frozenset[str] | None = None

    def _dimensions(self, ctx: TurnContext) -> Mapping[str, Annotator]:
        """This turn's dimension set: the snapshot ``before_turn`` stashed, so the after phase
        classifies under the taxonomy the turn started with even if the configured set was replaced
        mid-turn. Falls back to the live snapshot only when the stash is missing — ``before_turn``
        raised, and core swallowed it — where classifying under the current set beats not at all.
        """
        stashed = ctx.extras.get(EXTENSION_ID, {}).get("dimensions")
        return stashed if stashed is not None else self.provider.snapshot()

    def _classify_inline(self) -> bool:
        """Whether the after phase runs inline when an epilogue is registered: the factory's
        ``classify_inline`` when it gave one, else the ``set_epilogue(classify_inline=...)`` flag —
        the fallback for an app that does not configure annotations (ADR 0258). That flag is a slot
        core publishes on the host app; there is no other place to read it."""
        if self.classify_inline is not None:
            return self.classify_inline
        app = self._ctx.app if self._ctx is not None else None
        return bool(getattr(getattr(app, "state", None), "epilogue_classify_inline", False))

    @asynccontextmanager
    async def lifespan(self, ctx: ServerContext) -> AsyncIterator[DimensionProvider]:
        # Capturing the context is half the job — it carries the database, the runtime (and its
        # epilogue) and the background-task registry. The other half is the poller, when this
        # instance was started by a launcher that hands out the pair. The live provider is the
        # extension's state (ADR 0256): what the status route reports on.
        self._ctx = ctx
        target = launcher_target()
        if target is None:
            # Not launcher-supervised, or a launcher older than the route: code-declared dimensions
            # only, which is exactly the behaviour before any of this existed.
            yield self.provider
            return
        url, token = target
        poller = DimensionPoller(self.provider, url, token, interval_s=annotations_refresh_interval_s())
        task = asyncio.create_task(poller.run())
        # Registered for the same bookkeeping every other background task gets. Note this does not
        # buy the shutdown grace: extension lifespans exit *before* the app drains that set, which
        # is why the task is cancelled here rather than left to it.
        ctx.background_tasks.add(task)
        task.add_done_callback(ctx.background_tasks.discard)
        try:
            yield self.provider
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await poller.aclose()

    async def before_turn(self, ctx: TurnContext, db: Database) -> None:
        # Snapshot first, and unconditionally: the after phase reads what this turn started with,
        # so the stash must happen even when there is nothing to classify before the reply.
        dimensions = self.provider.snapshot()
        ctx.extras.setdefault(EXTENSION_ID, {})["dimensions"] = dimensions
        before = {name: a for name, a in dimensions.items() if a.phase == "before"}
        if not before or not ctx.user_text:
            return
        text = TurnText(
            user_text=ctx.user_text,
            assistant_text="",
            conversation=user_messages_from_run_input(ctx.run_input),
        )
        # classify_annotations runs sync classifiers in a worker thread itself, so a blocking
        # LLM call never stalls the event loop; awaited here so a disconnect cancels mid-flight.
        applied = await classify_annotations(before, text, "before", conversation_id=ctx.conversation_id)
        ctx.extras.setdefault(EXTENSION_ID, {})["before"] = applied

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
        before = _before(ctx)
        if not before:
            return
        from rb2.ext.record import CORE

        store = AguiStore(self._ctx.db)
        store._txn = txn.scoped(CORE.module_id)  # noqa: SLF001 — deliberate ambient-txn binding
        try:
            store.store_annotations(ctx.tenant_id, ctx.conversation_id, turn_index, before, merge=merge_annotations)
        finally:
            store._txn = None  # noqa: SLF001

    async def after_commit(self, ctx: TurnContext, turn_index: int, emit: Any) -> None:
        if not self._dimensions(ctx):
            return
        server = self._ctx
        epilogue = getattr(server.runtime, "epilogue", None)
        # Inline classification is an explicit opt-in — `annotations(classify_inline=True)`, or
        # `set_epilogue(classify_inline=True)` as the fallback (ADR 0018 amended, ADR 0258) — NOT
        # implied by registering an epilogue: a follow-up that never reads labels must not
        # silently move annotation onto the stream-holding path (ADR 0010 #2).
        if epilogue and self._classify_inline():
            previous_raw, applied = await self._annotate_turn(ctx, turn_index)
            # Same scratch dict the before phase uses — updated, not replaced, so the runtime's
            # epilogue hand-off (`applied`/`previous`) and this extension's own `before` coexist.
            ctx.extras.setdefault(EXTENSION_ID, {}).update(
                applied=applied,
                previous=normalize_stored_annotations(previous_raw) if previous_raw else None,
            )
            return
        if epilogue and self._hint_logged_for != (names := frozenset(self._dimensions(ctx))):
            # Producers will see `annotations={}` because classify_inline is off. The framework
            # can't tell a label-reading producer from one that ignores labels, so nudge once per
            # dimension set — harmless to ignore if no producer renders labels.
            self._hint_logged_for = names
            logger.warning(
                "epilogue producers received no labels because annotators are configured "
                "but classify_inline is off; pass annotations(..., classify_inline=True) "
                "if a producer renders labels (e.g. annotations_card), else ignore this"
            )
        # Off the request path as a fire-and-forget task (the response finishes without waiting
        # on classifier latency), tracked so shutdown can grace-then-cancel it.
        # This job outlives the turn's admission claim. Its own transaction checks the
        # conversation gravestone; inheriting the released claim would reject every write.
        with server.db.claim_scope(None):
            task = asyncio.create_task(self._run_annotation(ctx, turn_index))
        server.background_tasks.add(task)
        task.add_done_callback(server.background_tasks.discard)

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
        store = AguiStore(self._ctx.db)
        previous = await asyncio.to_thread(store.get_annotations, ctx.tenant_id, ctx.conversation_id)
        conversation = user_messages_from_log(await store.aload_events(ctx.tenant_id, ctx.conversation_id))
        text = TurnText(
            user_text=ctx.user_text,
            assistant_text=ctx.assistant_text or "",
            conversation=conversation,
        )
        applied = await annotate_turn(
            self._dimensions(ctx),
            text,
            conversation_id=ctx.conversation_id,
            turn_index=turn_index,
            store=partial(store.astore_annotations, ctx.tenant_id, merge=merge_annotations),
            precomputed=_before(ctx) or None,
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


def _build_router(hooks: _AnnotationHooks) -> Any:
    from .router import build_router  # noqa: PLC0415 — see the call site

    return build_router(hooks)


def _build(declared: dict[str, Annotator], *, classify_inline: bool | None = None) -> Extension:
    """The extension over one provider. The hooks are held in a local rather than read back off
    ``Extension.hooks`` (typed ``TurnHooks | None``) so the provider stays reachable concretely."""
    hooks = _AnnotationHooks(DimensionProvider(declared), classify_inline=classify_inline)

    def _config() -> dict:
        # Public and unauthenticated (`/api/config`), and snapshotted once at app build — so this
        # carries only what a console needs to show as "declared in code, edit it there": names,
        # phases, label sets. Never a prompt or a model. Configured dimensions are deliberately
        # absent: they arrive after this is frozen, and their reader is the launcher's record.
        return {
            "declared": [
                {"name": name, "phase": annotator.phase, "labels": list(annotator.labels)}
                for name, annotator in sorted(hooks.provider.declared.items())
            ]
        }

    return Extension(
        EXTENSION_ID,
        turn=Turn(hooks=hooks, capability=_AnnotationsCapability()),
        server=Server(
            # Imported here rather than at module scope: `router` imports this module for the
            # extension id, and it is the only part of this package that needs FastAPI.
            routers=[_build_router(hooks)],
            lifespan=hooks.lifespan,
            config=_config,
        ),
        console=Console(
            permissions=(
                ConsolePermission("admin:annotations:read", "Read annotation dimensions"),
                ConsolePermission("admin:annotations:manage", "Manage annotation dimensions"),
            )
        ),
    )


def extension() -> Extension:
    """The discovered extension, with no dimensions declared in code — installed means on, and inert
    until something registers a dimension (this is the ``rb2.extensions`` entry point)."""
    return _build({})


def annotations(*, classify_inline: bool | None = None, **annotators: Annotator) -> Extension:
    """The write-time annotation extension with the app's dimensions declared in code::

        app.use(annotations(topic=Annotator(...), language=Annotator(...)))

    ``classify_inline`` says where the after phase runs when an epilogue is registered: ``True``
    awaits it on the stream so producers that render labels (``annotations_card``) get them,
    ``False`` keeps it off the request path. Left ``None``, the ``set_epilogue(classify_inline=...)``
    flag decides, as it did before the feature took its own switch (ADR 0258).

    Values must be :class:`Annotator` instances — a bare classify callable is a natural mistake
    with this ``**kwargs`` API, so reject it here at registration rather than letting the
    per-turn path trip over ``.phase``/``.mode`` far from the cause. No annotators means a
    no-op extension (every hook returns immediately).

    ``use()`` replaces the discovered instance by id, so this object's provider is the one the
    hooks run against — anything attaching to the provider must reach it as the extension's state
    (``ExtensionState("annotations")``, ``runtime.extension_state("annotations")``) inside the
    lifespan, never through a factory's return value.
    """
    for name, annotator in annotators.items():
        if not isinstance(annotator, Annotator):
            raise TypeError(f"annotator {name!r} must be an annotations.Annotator, got {type(annotator).__name__}")
    return _build(dict(annotators), classify_inline=classify_inline)
