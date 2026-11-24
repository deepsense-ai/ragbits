"""The launcher-only surface of a configured taxonomy: try a dimension, and say what the loaded
ones are doing.

Configuring a dimension from a console (ADR 0078) put the taxonomy on the right side of the deploy
boundary and left two questions with no answer anywhere but a server log. Both are answered here,
and both have to be answered *in the instance* rather than in the launcher, for the same reason:
the model credentials, the model default and the classifier code are the project's, not the
launcher's. A preview run in the launcher would prove nothing about the process that actually
classifies.

**Preview** builds a throwaway annotator from a draft spec and classifies one sample. It never
touches the live :class:`DimensionProvider` — a draft an operator is still typing must not become
the taxonomy a turn is classified under — so what it costs is one model call and what it changes is
nothing. It is the only way to find out whether a prompt works *before* it starts running on every
turn of every conversation, and (because building the client is what fails when a key is missing)
the only way to learn that this instance cannot classify at all without waiting for a real turn.

**Status** reports what the loaded dimensions are observed to be doing, which revision this
instance is running, every dimension a turn classifies with and its effective source (declared or
configured), and the Insights readiness block (``ragbits.insights.v1`` §4, see
:mod:`rb2.annotations.readiness`). Observation, never prediction: see :class:`~rb2.annotations.llm.ClassifierProbe`
for why a taxonomy cannot be pronounced healthy at the moment it is built.

Guarded by the launcher's signature, on this surface's own scope. Not the project token: that one
travels the other way (instance → launcher, `poller.py`) and is verified in the launcher. Not
``analytics``'s scope either — each launcher-only surface owns one, and this one spends the
project's model budget where that one reads a database.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from rb2.ext.config import annotations_classify_timeout_s, pydantic_ai_model
from rb2.ext.http import extension_state, launcher_only

from . import TurnText
from .llm import DimensionSpec, build_annotator

if TYPE_CHECKING:
    from .serve import _AnnotationHooks

logger = logging.getLogger("rb2.annotations")

#: The scope a launcher token must carry for these routes. Named here rather than in
#: :mod:`rb2.serve.launcher`, the convention `rb2.analytics.access` states: each launcher-only
#: surface owns its own scope, and the launcher's ``identity::Scope`` is the registry of them.
SCOPE_ANNOTATIONS = "annotations"

require_launcher = launcher_only(SCOPE_ANNOTATIONS)

#: A sample is one message, not a transcript. Long enough for a real support email, short enough
#: that a preview cannot be used to push a large body through the model on the project's account.
MAX_SAMPLE_CHARS = 8000


class PreviewRequest(BaseModel):
    """A draft dimension and the text to try it on.

    ``dimension`` is a full :class:`DimensionSpec`, so the draft is validated by the same model that
    validates a stored one — a preview that accepted what a save would refuse would be a preview of
    something the operator cannot have.
    """

    model_config = ConfigDict(extra="forbid")

    dimension: DimensionSpec
    text: str


class PreviewResponse(BaseModel):
    """What the model said, and what it cost in wall-clock.

    ``labels`` is the classifier's answer already filtered to the declared set, primary first, and
    is empty when the classifier declined to call it (blank sample, or a client that could not be
    built — ``detail`` then says which).
    """

    labels: list[str]
    duration_ms: int
    detail: str = ""


def build_router(hooks: _AnnotationHooks) -> APIRouter:
    """The extension's routes, over the hooks that own the live provider.

    Takes ``hooks`` rather than reading ``app.state`` so the router is testable without an app, and
    because the routes that report on the *live* taxonomy need the object that owns it. Preview does
    not: a draft is classified in isolation, on purpose.
    """
    router = APIRouter()

    @router.post(
        "/api/annotations/preview",
        response_model=PreviewResponse,
        dependencies=[Depends(require_launcher)],
    )
    async def preview(body: PreviewRequest) -> PreviewResponse:
        text = body.text.strip()
        if not text:
            raise HTTPException(status_code=422, detail="Give me a sample message to classify.")
        if len(text) > MAX_SAMPLE_CHARS:
            raise HTTPException(status_code=422, detail=f"A sample is at most {MAX_SAMPLE_CHARS} characters.")
        try:
            annotator = build_annotator(
                body.dimension,
                default_model=pydantic_ai_model(),
                timeout_s=annotations_classify_timeout_s(),
            )
        except ImportError as exc:
            # The `llm` extra is missing entirely — the one failure that is about the image rather
            # than about this dimension, so it says so instead of blaming the prompt.
            raise HTTPException(status_code=501, detail=f"This project has no LLM client: {exc}") from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"This dimension cannot be built: {exc}") from exc

        started = time.perf_counter()
        try:
            # The whole conversation and the latest message are the same thing for a sample of one,
            # so both are filled and `spec.input` picks whichever it declares.
            outcome = await annotator.classify(TurnText(user_text=text, assistant_text="", conversation=text))
        # Both spellings: on Python 3.11+ `asyncio.TimeoutError` *is* the builtin, but on 3.10 —
        # which this package still supports — it is a separate class that the builtin does not
        # catch. Naming only the builtin there sent every slow model down the 502 branch below,
        # where `asyncio.TimeoutError`'s empty message rendered as "TimeoutError: " and told an
        # operator nothing.
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise HTTPException(
                status_code=504,
                detail="The model did not answer in time. A shorter prompt, or a faster model, usually fixes it.",
            ) from exc
        except Exception as exc:
            # A refusal, a bad key, a 5xx: the operator's next move depends on which, so the
            # provider's own message is the useful part and is passed through rather than summarized.
            raise HTTPException(status_code=502, detail=f"{type(exc).__name__}: {exc}") from exc
        duration_ms = round((time.perf_counter() - started) * 1000)

        labels = [outcome] if isinstance(outcome, str) else list(outcome or [])
        kept = [label for label in labels if label in body.dimension.labels]
        if labels and not kept:
            # The privacy contract, visible: what the model said was outside the declared set, so a
            # turn would have stored nothing. Better seen here than inferred from an empty column.
            return PreviewResponse(
                labels=[],
                duration_ms=duration_ms,
                detail="The model answered outside the label set, so a turn would store nothing.",
            )
        detail = "" if kept else "The classifier made no call on this sample."
        return PreviewResponse(labels=kept, duration_ms=duration_ms, detail=detail)

    @router.get("/api/annotations/status", dependencies=[Depends(require_launcher)])
    async def status(request: Request) -> dict[str, Any]:
        return _provider(request, hooks).status(await _labelled(request))

    return router


async def _labelled(request: Request) -> Any:
    """Whether anything is labelled yet, for the readiness block — ``None`` when the server has no
    open database to ask (a bare router in a test) or the read fails. Never raises: a status answer
    that failed over its readiness line would hide the per-dimension health it exists to show."""
    from .serve import labelled_conversations  # noqa: PLC0415 — serve builds this router

    db = getattr(request.app.state, "db", None)
    if db is None:
        return None
    try:
        return await asyncio.to_thread(labelled_conversations, db)
    except Exception:
        logger.exception("could not read whether any conversation is labelled")
        return None


def _provider(request: Request, hooks: _AnnotationHooks) -> Any:
    """The live provider: the extension's state if it is running, else the hooks this router was
    built over.

    ``use()`` replaces the discovered extension by id, so on an app that declared dimensions in code
    the running provider is the one its lifespan yielded (ADR 0256) — not the one this router closed
    over at discovery. Reading it there is what keeps the status honest on such an app; the closure
    is the fallback for an app with no running state, which is every test that drives the router
    alone.
    """
    from .serve import EXTENSION_ID  # noqa: PLC0415 — serve builds this router; circular at module scope

    live = extension_state(request, EXTENSION_ID, required=False)
    return live if live is not None else hooks.provider
