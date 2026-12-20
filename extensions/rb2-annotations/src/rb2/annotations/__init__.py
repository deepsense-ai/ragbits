"""Write-time annotations: content-free labels attached to a conversation as its turn persists.

The framework ships the mechanism, the consumer ships the taxonomy (the same opt-in split as
retention): no annotators configured means nothing extra runs — no classifier calls, no labels,
an unchanged persist path. Topic classification is just the first annotator a deployment
configures; sentiment, language, resolved/unresolved all ride the same seam.

Two contracts make annotations safe to keep long after the conversation's content expires:

- **Privacy**: an annotation is always a value from the annotator's closed label set — never a
  quote. A classifier returning anything outside its declared labels is dropped (and logged),
  so free text cannot leak into metadata by accident. Labels therefore survive retention purges
  of the content classes.
- **Best-effort**: every failure is logged and swallowed — a broken classifier can never fail a
  turn or a response. "No annotators" is just the empty case of the same contract: a missing
  annotation is absent data, never an error.

An annotator declares a ``phase`` (see ``Annotator``): ``"after"`` (default) classifies post-commit,
off the response's latency path and able to see the assistant reply; ``"before"`` classifies before
the agent answers so its labels can be handed to the agent to inform the response. Both are
best-effort and both store through the same post-commit write (see below), so a turn writes its
``before`` and ``after`` labels together.

**This module is deliberately host-agnostic — it owns the annotation contract, not the storage.**
The module itself imports only the standard library and never touches a database: classification
(:func:`classify_annotations`) is pure compute, the merge semantics (:func:`merge_annotations`) are a
pure function, and persistence goes through an injected :class:`AnnotationStore` — an ``async``
callable the host provides. The ``rb2-annotations`` distribution is not dependency-free, though: it
also ships the serve extension (:mod:`rb2.annotations.serve`) and the LLM classifier
(:mod:`rb2.annotations.llm`), and depends on ``ragbits``, ``fastapi``, ``pydantic`` and ``rb2-db``.
In this repo the host is the ``ragbits`` serving layer (``AguiStore.astore_annotations`` writes
``conversations.metadata``); another host can import this module alone and implement the same callable
over its own store. Likewise the *text* being classified is handed in by the host (:class:`TurnText`)
— this module never reads an event log.

Per dimension the stored shape is: an annotator-chosen **payload** describing the latest turn's
labels — by default ``main`` (the primary/most-dominant label) plus ``additional`` (any other
labels that turn) — with the framework's stamps on top: ``seen`` (every label the conversation ever
received), ``version`` (the annotator's taxonomy revision — a prompt rewrite is a taxonomy change,
see ``Annotator.version``) and ``turn_index`` (the turn that produced them). The payload shape is
the annotator's call (see ``Annotator.render``): a single-label dimension stores just ``main``, a
ranked one stores ``main``/``additional``. Semantics
are **sticky**: the payload tracks the latest classification while ``seen`` only ever grows —
policies must read ``seen`` (a conversation that touched a sensitive topic once stays flagged even
if later turns move on). :func:`merge_annotations` is the single definition of these semantics —
every host's storage implementation goes through it, so stickiness cannot drift per host.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, cast

logger = logging.getLogger("rb2.annotations")

__all__ = [
    "AnnotationStore",
    "Annotator",
    "AppliedAnnotation",
    "TurnText",
    "annotate_turn",
    "annotations",
    "classify_annotations",
    "merge_annotations",
    "normalize_stored_annotations",
    "ranked_labels",
    "single_label",
]


@dataclass(frozen=True)
class TurnText:
    """The transient content handed to classifiers — passed through, never stored by this module.

    ``user_text``/``assistant_text`` are the *latest* turn. ``conversation`` is the whole thread's
    user-message transcript (every user turn so far, current included, oldest→newest) — so an
    annotator can classify the conversation as a whole rather than only its last turn. **The host
    assembles all three** (in this repo: ``serve.events.user_messages_from_log`` /
    ``user_messages_from_run_input`` over the AG-UI event log; another host builds them from its
    own history rows). ``conversation`` is ``None`` only when the caller has no history to assemble
    (e.g. a classifier invoked directly in a test); annotators that only care about the last turn
    can ignore it.
    """

    user_text: str | None
    assistant_text: str
    conversation: str | None = None


def ranked_labels(labels: list[str]) -> dict:
    """Multi-label with an explicit primary: element 0 is the dominant label, the rest follow.

    The default ``Annotator.render`` — the primary lands in ``main`` and any others in
    ``additional`` (empty when a single label applied).
    """
    return {"main": labels[0], "additional": labels[1:]}


def single_label(labels: list[str]) -> dict:
    """Single-label dimension: the one label under ``main``, with no ``additional`` key.

    For dimensions that can only ever yield one label (e.g. a sensitive/other flag) — keeps the
    universal ``main`` key so a policy consumer reads it the same way as a ranked dimension, but
    drops the always-empty ``additional`` a ranked render would carry.
    """
    return {"main": labels[0]}


def normalize_stored_annotations(stored: dict | None) -> dict[str, list[str]]:
    """Reconstruct the clean ``{dimension: [label, ...]}`` shape (primary first) from the raw stored
    ``metadata.annotations`` record ``{name: {main, additional, seen, version, turn_index}}``.

    The single place that knows the stored record's shape, so callers (e.g. the epilogue's
    ``previous_annotations``) read labels the same way as this turn's applied labels. Tolerant by
    design: a record with no ``main`` (a custom ``render``) yields whatever ``additional`` it has, and
    a non-dict record is skipped — it never raises.
    """
    result: dict[str, list[str]] = {}
    for name, record in (stored or {}).items():
        if not isinstance(record, dict):
            continue
        main = record.get("main")
        labels = ([main] if main else []) + list(record.get("additional") or [])
        result[name] = labels
    return result


@dataclass(frozen=True)
class Annotator:
    """One consumer-declared annotation dimension: a closed label set and a way to pick from it.

    ``classify`` gets the turn's text and returns a label from ``labels``, a list of labels when
    several apply (multi-label dimensions like topic), or ``None`` for "no call" — either directly
    (a sync callable, run in a worker thread so a blocking LLM call never stalls the event loop) or
    as an awaitable (an ``async def``, awaited on the host's loop — the natural shape for an
    async-stack host; a client disconnect then cancels it and aborts the call mid-flight). The
    intended production default is a small-LLM classifier over the closed list; a rule-based callable
    works the same and keeps tests key-free. ``version`` names the taxonomy revision so stored labels
    stay interpretable after the taxonomy evolves — and bump it whenever the dimension's *meaning*
    changes, which includes rewriting a classifier's prompt with the label set untouched: rows
    produced before and after such a rewrite mean different things. The stamp names the taxonomy of
    the latest write — :func:`merge_annotations` restamps the record on every turn while ``seen``
    only grows, so ``seen``-only labels may predate the stamped version. A record untouched since a
    bump keeps its old stamp and old meaning, never backfilled.

    ``render`` turns this turn's in-set labels into the stored per-turn payload — the annotator's
    own decision, since "which label is primary" and "is there an ``additional`` at all" are
    dimension-specific, not universal. It receives the deduped, in-set label list (order as the
    classifier returned it) and returns the payload dict merged under ``annotations.<name>``. The
    default ``ranked_labels`` treats element 0 as the dominant label; ``single_label`` suits a
    one-label dimension; a consumer may pass any ``list[str] -> dict``. It owns only the payload:
    the framework always stamps ``seen`` (the sticky union), ``version`` and ``turn_index`` on top,
    and only ever hands ``render`` values already filtered to the closed ``labels`` set — so a
    render cannot leak free text or break the privacy/stickiness contracts.

    ``phase`` declares WHEN, relative to the agent's response, the dimension is classified.
    ``"after"`` (default) runs post-commit — off the response's latency path and able to see the
    assistant reply (``TurnText.assistant_text``); the right default for analytics/policy labels.
    ``"before"`` runs *before* the agent answers, so its labels can be handed to the agent
    (``UserContext.annotations``) to inform the response — a ``before`` annotator never sees the
    reply (there is none yet) and classifies ``user_text`` plus the conversation-so-far. Both phases
    are best-effort and store into the same post-commit merge.

    ``mode`` declares whether the dimension runs inline or via a (future) batch engine. ``"inline"``
    (default) runs in-process, while the plaintext is in memory anyway — the only mode compatible
    with encrypted-at-rest content. ``"deferred"`` declares intent for a future batch engine
    (cheaper via batch APIs, at the price of lag); until that engine exists deferred annotators are
    skipped with a warning, never silently run.
    """

    labels: tuple[str, ...]
    classify: Callable[[TurnText], str | list[str] | None | Awaitable[str | list[str] | None]]
    render: Callable[[list[str]], dict] = ranked_labels
    version: str = "1"
    mode: Literal["inline", "deferred"] = "inline"
    phase: Literal["before", "after"] = "after"

    def __post_init__(self) -> None:
        # Runtime guards for the dynamic path (fields built from config, not literals) — the
        # Literal annotations only cover callers ty can check statically.
        if self.mode not in ("inline", "deferred"):
            raise ValueError(f"annotator mode must be 'inline' or 'deferred', got {self.mode!r}")
        if self.phase not in ("before", "after"):
            raise ValueError(f"annotator phase must be 'before' or 'after', got {self.phase!r}")


@dataclass(frozen=True)
class AppliedAnnotation:
    """One annotator's result for a turn: the in-set ``labels``, the rendered ``payload``, and the
    taxonomy ``version``. Produced by :func:`classify_annotations`, consumed by the host's
    :class:`AnnotationStore` — decoupling classification (which may run before or after the
    response) from the single post-commit storage write, and carrying everything the store needs so
    it doesn't need the ``Annotator`` objects back.
    """

    labels: list[str]
    payload: dict
    version: str


class AnnotationStore(Protocol):
    """The host-provided persistence seam: store one turn's applied annotations.

    The host owns everything storage-shaped — where the labels live, its own locking/atomicity, and
    the read side. The one semantic obligation is to merge through :func:`merge_annotations` (under
    whatever concurrency control makes that read-merge-write safe in the host's store), so the
    sticky-``seen`` contract holds identically everywhere. Host-specific identity (a tenant id, a
    user key) is deliberately NOT part of this signature — the host binds it when constructing the
    callable (a closure or ``functools.partial``), keeping the contract portable across hosts whose
    key shapes differ. Called post-commit and best-effort: a raise is caught and logged by
    :func:`annotate_turn`, never propagated.
    """

    async def __call__(self, conversation_id: str, turn_index: int, applied: dict[str, AppliedAnnotation]) -> None: ...


def merge_annotations(existing: dict, applied: dict[str, AppliedAnnotation], turn_index: int) -> dict:
    """The one definition of the stored-shape semantics: merge a turn's results into what a
    conversation already carries. Pure — every host's :class:`AnnotationStore` delegates here.

    Per dimension: the annotator-owned payload (e.g. ``main``/``additional``, or just ``main``)
    is spread first so the framework-owned stamps always win; ``seen`` accumulates every label the
    conversation ever received (sticky — policies read ``seen``); ``version``/``turn_index`` stamp
    the producing taxonomy and turn. Dimensions absent from ``applied`` pass through untouched.
    Returns a new dict; ``existing`` is not mutated.
    """
    merged = dict(existing)
    for name, item in applied.items():
        previous = merged.get(name) or {}
        seen = sorted(set(previous.get("seen") or []) | set(item.labels))
        merged[name] = {
            **item.payload,
            "seen": seen,
            "version": item.version,
            "turn_index": turn_index,
        }
    return merged


async def classify_annotations(
    annotators: Mapping[str, Annotator],
    text: TurnText,
    phase: Literal["before", "after"],
    *,
    conversation_id: str = "?",
) -> dict[str, AppliedAnnotation]:
    """Run the annotators of ``phase`` over one turn's text — best-effort, no I/O of its own.

    A classifier may return a single label, a list of labels (a multi-label dimension like topic),
    or ``None`` — directly or as an awaitable. Sync classifiers run in a worker thread (a blocking
    LLM call must not stall the event loop); async ones are awaited in place, so a client disconnect
    cancels one mid-flight. Returns the applied results by annotator name. Never raises: a classifier
    or render error, or a wholly out-of-set result, skips that annotator (logged); the rest still
    apply. A ``CancelledError`` from an awaited classifier propagates — cancellation is not swallowed
    (``except Exception`` never catches it). The ``phase`` filter runs before the ``mode`` check, so a
    deferred annotator warns exactly once (in its own phase's pass), not in every pass.

    ``annotators`` is a read-only ``Mapping``, not a ``dict``, because a host whose dimension set can
    change at runtime hands one turn an immutable snapshot of it — one turn is classified under one
    taxonomy, and this function is given no way to mutate what the next turn will see.
    """
    applied: dict[str, AppliedAnnotation] = {}
    for name, annotator in annotators.items():
        if annotator.phase != phase:
            continue
        if annotator.mode != "inline":
            # Declared for the future batch engine — skipping is the honest behaviour until it
            # exists (running it inline would grant a freshness the consumer opted out of).
            logger.warning(
                "annotator %r is mode=%r — deferred engine not implemented yet, skipped", name, annotator.mode
            )
            continue
        try:
            if inspect.iscoroutinefunction(annotator.classify):
                outcome = await annotator.classify(text)
            else:
                # Sync classifier: off the loop so a slow rule/LLM can't block other turns. A sync
                # callable that hands back an awaitable (e.g. `lambda t: async_classify(t)`) is then
                # awaited on the loop so it, too, is cancellable.
                outcome = await asyncio.to_thread(annotator.classify, text)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            # Both branches are fully unwrapped by here; the cast just says so to the type checker.
            result = cast("str | list[str] | None", outcome)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("annotator %r failed (conversation=%s)", name, conversation_id)
            continue
        if result is None:
            continue
        raw = [result] if isinstance(result, str) else list(result)
        # The privacy contract: only values from the declared closed set may be stored. Drop the
        # out-of-set ones (deduping while preserving the classifier's order).
        labels: list[str] = []
        for label in raw:
            if label not in annotator.labels:
                logger.warning("annotator %r returned out-of-set label %r — dropped", name, label)
                continue
            if label not in labels:
                labels.append(label)
        if not labels:
            continue
        # Render the payload here, guarded like classify: render is consumer code, so a failure must
        # skip just this annotator (never raise out, never poison the host's store write).
        try:
            payload = annotator.render(labels)
        except Exception:
            logger.exception("annotator %r render failed (conversation=%s)", name, conversation_id)
            continue
        applied[name] = AppliedAnnotation(labels=labels, payload=payload, version=annotator.version)
    return applied


async def annotate_turn(
    annotators: Mapping[str, Annotator],
    text: TurnText,
    *,
    conversation_id: str,
    turn_index: int,
    store: AnnotationStore,
    precomputed: dict[str, AppliedAnnotation] | None = None,
) -> dict[str, list[str]]:
    """Post-commit annotation: classify the ``after``-phase annotators over ``text``, merge any
    ``precomputed`` ``before``-phase results (classified earlier, pre-response), and hand the union
    to the host's ``store`` in one call. Returns the applied label lists.

    Classification is awaited on the loop (async classifiers abort mid-flight on a client disconnect);
    a ``CancelledError`` during classification propagates, meaning no store and no labels — fine,
    annotation is best-effort. Never raises otherwise — a failing store is logged and swallowed, the
    same contract as a failing classifier.
    """
    applied: dict[str, AppliedAnnotation] = dict(precomputed or {})
    # `after` classified here; distinct names across phases, so this never clobbers a before result.
    applied.update(await classify_annotations(annotators, text, "after", conversation_id=conversation_id))
    if not applied:
        return {}
    try:
        await store(conversation_id, turn_index, applied)
    except Exception:
        logger.exception("annotation store failed (conversation=%s)", conversation_id)
    return {name: item.labels for name, item in applied.items()}


if TYPE_CHECKING:
    from rb2.ext import Extension


def annotations(*, classify_inline: bool | None = None, **annotators: Annotator) -> Extension:
    """Configure annotation dimensions. Keep the serving layer lazy for record readers."""
    from .serve import annotations as configure

    return configure(classify_inline=classify_inline, **annotators)
