"""Turn epilogue: post-commit follow-up events appended to a turn's response stream.

Once a turn has committed, the server runs any app-registered **epilogue producers**
(``RagbitsApp.set_epilogue``) and appends the AG-UI events they return to the *same* response
stream, right after the reply — a "follow-up" the frontend renders below the message. It's the
general form of "the turn wants to say one more thing once it's done": the first producer shipped is
:func:`annotations_card` (surface the write-time classification as a card), but usage summaries,
suggested replies, moderation notices, etc. are just more producers.

Producers are **async** and run on the event loop inside the turn's producer task. They only speak
to the stream, so a turn whose consumer has detached skips them; the after-commit hooks before them
are part of the turn's commit and finish either way (ADR 0164). Work that should not wait for the
commit at all belongs in an after-reply producer (``rb2.core.after_reply``). Each is best-effort:
a producer that raises is logged and skipped, and the committed turn is unaffected. Emitting into
the stream means it stays open for the producer's latency (that is the "follow-up" delay) — so the
epilogue is opt-in; an app that registers none keeps the persist path unchanged (annotation, if any,
runs off-path in the background as before).

Epilogue events are adapter-independent: the server injects them onto the SSE queue *after* the
adapter's reply stream ends (``AgentRuntime._produce_turn`` in ``rb2/core/runtime.py``), so they reach the client on
every adapter (Claude, OpenAI, Pydantic). This is not the ADR 0009 case — that limitation is
about events a served *function* yields inside its own stream (routed through the adapter's
``transform_stream``, forwarded only by the Pydantic pass-through), not these post-stream events.

This is distinct from the ``ragbits.followup_messages`` event (suggested *user* replies) — that is a
specific frontend affordance; an epilogue is a server-side per-turn hook that can emit any events.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ag_ui.core import BaseEvent, CustomEvent

#: ``ragbits.annotations`` — this turn's write-time classification labels, for the frontend to render
#: as a card. Payload: ``{"annotations": {dimension: [label, ...]}}``.
ANNOTATIONS_EVENT = "ragbits.annotations"

#: Default wall-clock budget for the whole post-turn epilogue (the inline classify, when opted in, plus
#: all producers). On expiry the remaining follow-up is dropped and the stream closes — a slow producer
#: can never hold the response open indefinitely (ADR 0013, ADR 0018). Override per app via
#: ``RagbitsApp.set_epilogue(..., budget_s=...)``.
DEFAULT_EPILOGUE_BUDGET_S = 15.0


#: Where the ``rb2-annotations`` extension leaves this turn's results for the epilogue — its
#: own ``ctx.extras[<extension id>]`` scratch, ``{"applied": {dimension: [label, ...]},
#: "previous": ... | None}``. Core names the **slot it reads**, never the extension (ADR 0020), so
#: this is a literal here and ``rb2.annotations.serve.EXTENSION_ID`` is a literal there; the
#: extension's own test pins them equal, which is what keeps a rename from leaving the runtime
#: reading ``{}`` forever.
ANNOTATIONS_EXTRA_KEY = "annotations"


@dataclass(frozen=True)
class Epilogue:
    """The committed turn's context handed to each epilogue producer.

    ``annotations`` is this turn's applied labels (``{dimension: [label, ...]}``, ``{}`` when no
    annotators are configured, none matched, or the epilogue did not opt into inline classification —
    see ``classify_inline`` on ``set_epilogue``). ``previous_annotations`` is the conversation's stored
    annotations *before* this turn, in the **same** ``{dimension: [label, ...]}`` shape as
    ``annotations`` (primary label first, ``None`` when there were none) — so a producer diffs current
    against previous the same way and never touches the internal storage record. (The sticky ``seen``
    set, ``version`` and ``turn_index`` are not exposed here; add a typed accessor if a producer ever
    needs them.) ``status`` is the recorded turn status. Today it is always ``"active"``: the epilogue
    only runs for a committed turn that neither errored nor was cancelled (see the guard in
    ``serve/app.py``). The field is kept so a producer's contract is stable if a future change lets the
    epilogue run on other statuses — do not assume it can currently be anything but ``"active"``.
    """

    tenant_id: str
    conversation_id: str
    turn_index: int
    user_text: str | None
    assistant_text: str
    annotations: dict[str, list[str]]
    previous_annotations: dict[str, list[str]] | None
    status: str


#: An epilogue producer: given the committed turn, return AG-UI events to append after the reply
#: (or ``None``/``[]`` for nothing). Async so it runs on the loop and is cancellable.
EpilogueProducer = Callable[[Epilogue], Awaitable[list[BaseEvent] | None]]


async def annotations_card(epilogue: Epilogue) -> list[BaseEvent]:
    """Built-in producer: emit this turn's classification labels as a ``ragbits.annotations`` event.

    Reuses the after-phase annotation result already on ``epilogue`` — no extra classification. Emits
    nothing when the turn produced no labels.
    """
    if not epilogue.annotations:
        return []
    return [CustomEvent(name=ANNOTATIONS_EVENT, value={"annotations": epilogue.annotations})]
