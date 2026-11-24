"""Message ratings for the ragbits serving layer — a serve extension.

Thumbs up/down on ONE assistant message, with an optional reason — and, when the application opts
in with ``feedback(conversation_rating=True)``, one 0-5 rating of the whole conversation by its
owner (ADR 0287), stored in a table of its own. Thumbs are high volume, idempotent:
re-voting overwrites, un-voting deletes. It is a quality *signal* — a deliberately different
record from a filed bug report (see ``rb2-bugreports``), which is append-only and carries a
triage lifecycle.

Installing this distribution turns the feature on: the ``rb2.extensions`` entry point below
contributes the ``feedback/message_feedback`` table (a :class:`rb2.db.Schema`), the
``/api/feedback`` routes, the ``features.feedback`` announcement the widget renders its thumbs
from, the ``augment_conversation`` read hook that seeds those thumbs on replay, and the erasure
that scrubs a conversation's ratings inside core's erase transaction (ADR 0064). With
``rb2-analytics`` installed, the ``rb2.analytics.datasets`` entry point contributes
``feedback.conversation_ratings`` (:mod:`rb2.feedback.analytics`).

Everything a client sends crosses a trust boundary here: ``extra="forbid"`` on the request body —
a client cannot smuggle a ``tenant_id``/``user_id`` past the endpoint (identity comes from the
``Principal``, never the payload); ``category`` is a ``Literal`` rather than a CHECK constraint,
so widening the set stays a code change.
"""

from __future__ import annotations

import asyncio
import logging
import warnings
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from rb2.ext import (
    WEB_CHANNEL_ID,
    ConversationReads,
    Data,
    Erasure,
    Extension,
    Server,
    ServerContext,
    WebSurface,
)

from .store import (
    EXTENSION_ID,
    SCHEMA,
    ConversationRatingStore,
    FeedbackStore,
    erase_conversation,
    erase_tenant,
)

logger = logging.getLogger("serve")

Rating = Literal["up", "down"]

#: Why a reply was rated down. Open set by design — widen it here, not in the DDL.
FeedbackCategory = Literal["incorrect", "incomplete", "unsafe", "unhelpful", "slow", "other"]

#: The conversation rating's scale (ADR 0287): integers only, and 0 is a rating, not "unrated".
CONVERSATION_RATING_MIN = 0
CONVERSATION_RATING_MAX = 5

COMMENT_MAX_CHARS = 4_000
_ID_MAX_CHARS = 200


def _blank_to_none(value: str | None) -> str | None:
    """Whitespace-only text is absence, not content — store NULL rather than '   '."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


class FeedbackRequest(BaseModel):
    """A thumbs up/down on one assistant message, with an optional reason and note.

    ``category``/``comment`` distinguish **absent** from **explicitly null**, and the difference is
    load-bearing:

    - *absent* (the widget pressing a thumb) means "set the rating, leave any note I already wrote
      alone". Without this, pressing 👎 a second time — or a rating-only write landing after the
      note it raced — silently destroys text the user typed.
    - *explicitly null* (the note form saving with the fields cleared) means "remove the note".

    They move as a unit: naming either one in the body applies both, because the only client that
    sends them sends them together. ``detail_provided`` is what the store keys the UPDATE off.
    """

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=_ID_MAX_CHARS)
    message_id: str = Field(min_length=1, max_length=_ID_MAX_CHARS)
    rating: Rating
    category: FeedbackCategory | None = None
    comment: str | None = Field(default=None, max_length=COMMENT_MAX_CHARS)

    @field_validator("comment")
    @classmethod
    def _normalize_comment(cls, value: str | None) -> str | None:
        return _blank_to_none(value)

    @property
    def detail_provided(self) -> bool:
        """Did the caller speak about the note at all (as opposed to only rating the message)?"""
        return bool({"category", "comment"} & self.model_fields_set)


class ConversationRatingRequest(BaseModel):
    """``PUT /api/feedback/conversations/{id}/rating``: a strict integer 0-5 and nothing else.

    ``StrictInt`` because ``3.0``, ``"3"`` and ``true`` are not ratings a person gave — coercing
    them would store a number nobody chose. ``extra="forbid"``: identity is the principal's, never
    the body's. There is no ``null`` write; clearing is ``DELETE``."""

    model_config = ConfigDict(extra="forbid")

    rating: StrictInt = Field(ge=CONVERSATION_RATING_MIN, le=CONVERSATION_RATING_MAX)


class _FeedbackReads(ConversationReads):
    def __init__(self, conversation_rating: Callable[[], bool] = lambda: False) -> None:
        self._conversation_rating = conversation_rating

    async def augment_conversation(self, principal: Any, db: Any, payload: dict) -> dict:
        """Merge the owner's stored ratings into the replay payload (keyed by message id), so a
        reloaded conversation shows the thumbs the user already gave. Owner-private: a share
        recipient sees none — the owner's ratings are the owner's, not part of what a share
        grants."""
        # The conversation rating rides beside the thumbs: ``null`` is unrated, and a non-owner —
        # like an app that does not offer ratings — always sees ``null`` (ADR 0287).
        payload["conversation_rating"] = None
        if not payload.get("owned"):
            payload["feedback"] = {}  # key presence says the feature is on; the ratings stay the owner's
            return payload
        rows = await FeedbackStore(db).aload_feedback(principal.tenant_key, payload["conversation_id"])
        payload["feedback"] = {
            row["message_id"]: {"rating": row["rating"], "category": row["category"], "comment": row["comment"]}
            for row in rows
        }
        if self._conversation_rating():
            payload["conversation_rating"] = await ConversationRatingStore(db).aget(
                principal.tenant_key, payload["conversation_id"]
            )
        return payload


class FeedbackSink(Protocol):
    """Notified after a rating is stored. Not a store — an *outlet*.

    The rating itself lives in this extension's table and nowhere else; a sink exists so a feature
    that has its own downstream (a mounted ragbits v1 ``ChatInterface`` with a ``save_feedback``
    implementation, an analytics pipeline) still hears about it. Called best-effort: a sink that
    raises is logged, never propagated — the user's rating was recorded, and failing their request
    afterwards would be a lie.

    Sinks hear message thumbs only: a conversation rating is a different record (no message, a
    0-5 number) and is not fanned out, so an existing sink never receives a shape it cannot read.
    """

    async def __call__(self, request: FeedbackRequest, principal: Any) -> None: ...


#: Attribute the registrations are parked on. Not a module global: two apps in one process (tests,
#: an embedding host) must not see each other's sinks.
_REGISTRY_ATTR = "_ragbits_feedback_registrations"


def register(app: Any, *, sink: FeedbackSink | None = None, config: dict | None = None) -> None:
    """Deprecated (ADR 0258): configure ``feedback(sinks=[...], config=...)`` in
    ``app.configure([...])`` instead. Warns, then does what :func:`_register` does."""
    warnings.warn(
        "rb2.feedback.register(app, ...) is deprecated — configure feedback(sinks=[...], config=...) "
        "in app.configure([...]) (ADR 0258)",
        DeprecationWarning,
        stacklevel=2,
    )
    _register(app, sink=sink, config=config)


def _register(app: Any, *, sink: FeedbackSink | None = None, config: dict | None = None) -> None:
    """Attach a downstream sink and/or a config override to ``app``'s feedback feature.

    Call before ``app.fastapi()``: the extension reads these in its ``configure`` hook, which the
    application runs at build time. ``config`` is merged over the defaults below one level deep —
    a nested mapping like ``{"like": {"enabled": False}}`` updates that entry's keys rather than
    replacing the entry — so a caller can turn a thumb off or attach a form without restating the
    rest. The merged result is served verbatim in the public, unauthenticated ``/api/config``
    payload: never put secrets (tokens, keys, internal URLs) in ``config``.

    What the deprecated :func:`register` does, without the warning — for a bridge inside the
    framework that still registers on the application's behalf. It is deliberately
    registration-time and order-independent — an extension must not depend on running before
    another (``rb2.core.extension``).
    """
    registrations = getattr(app, _REGISTRY_ATTR, None)
    if registrations is None:
        registrations = {"sinks": [], "config": {}}
        setattr(app, _REGISTRY_ATTR, registrations)
    if sink is not None:
        registrations["sinks"].append(sink)
    if config:
        registrations["config"] = _merge_over(registrations["config"], config)


def _merge_over(base: dict, override: dict) -> dict:
    """Merge ``override`` onto ``base``, one level deep.

    Where both sides hold a dict, the entry's keys are updated instead of the entry being replaced
    wholesale — so ``{"like": {"enabled": False}}`` keeps ``like.form``. One level only: the config
    entries are flat by construction, and a recursive merge would promise more than the shape needs.
    """
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        merged[key] = {**current, **value} if isinstance(current, dict) and isinstance(value, dict) else value
    return merged


def _defaults() -> dict:
    return {
        "like": {"enabled": True, "form": None},
        "dislike": {"enabled": True, "form": None},
        # The server owns the reason vocabulary (it validates it on the way in), so the widget
        # renders the choices it is given instead of hardcoding a copy that can drift.
        "categories": list(get_args(FeedbackCategory)),
        "conversation_rating": {"enabled": False},
    }


def _conversation_rating_announcement(enabled: bool) -> dict:
    """``features.feedback.conversation_rating`` as ADR 0287 states it."""
    if not enabled:
        return {"enabled": False}
    return {"enabled": True, "min": CONVERSATION_RATING_MIN, "max": CONVERSATION_RATING_MAX}


#: The config entry that switches each rating on — the same keys the widget reads its thumbs from.
_RATING_CONFIG_KEYS: dict[str, str] = {"up": "like", "down": "dislike"}


def enabled_ratings(config: dict) -> frozenset[str]:
    """The ratings ``config`` switches on. Read exactly as the widget reads it (``enabled`` must be
    ``true``), so the endpoint accepts precisely the thumbs the UI shows — a disabled rating is
    refused, not merely hidden."""
    enabled = set()
    for rating, key in _RATING_CONFIG_KEYS.items():
        entry = config.get(key)
        if isinstance(entry, dict) and entry.get("enabled") is True:
            enabled.add(rating)
    return frozenset(enabled)


@dataclass(frozen=True)
class FeedbackState:
    """The extension's state (ADR 0256): what its lifespan yields and :func:`notify_sinks` reads.

    ``sinks`` are this app's — the factory's plus any registered — so two apps in one process never
    hear each other's ratings. ``background_tasks`` is the server's tracked task set the lifespan
    was handed; ``None`` for an app built without the serve lifespan. ``ratings`` are the ratings
    the app's config enables — ``POST /api/feedback`` refuses any other. ``conversation_rating`` is
    whether the application offers the 0-5 conversation rating; while ``False`` every rating route
    answers 404, whatever a client shows."""

    sinks: tuple[FeedbackSink, ...] = ()
    background_tasks: set[asyncio.Task] | None = None
    ratings: frozenset[str] = frozenset(_RATING_CONFIG_KEYS)
    conversation_rating: bool = False


#: Fallback strong references for an app built outside the serve lifespan (nothing to hand them to).
_orphan_tasks: set[asyncio.Task] = set()


async def _run_sinks(sinks: list[FeedbackSink], request: FeedbackRequest, principal: Any) -> None:
    for sink in sinks:
        try:
            await sink(request, principal)
        except Exception:
            logger.exception("feedback sink %r failed for message %s", sink, request.message_id)


def notify_sinks(app: Any, request: FeedbackRequest, principal: Any) -> None:
    """Fan a stored rating out to this app's sinks — off the request path.

    A sink is someone else's downstream (a v1 ``save_feedback`` implementation, an analytics
    pipeline) and can be arbitrarily slow. The rating is already stored by the time this is called,
    so making the user wait on it would add latency to a thumbs-up for no benefit to them. The sinks
    and the task set are the extension's :class:`FeedbackState`, read from the app's extension-state
    registry (ADR 0256); the task is tracked on the server's background tasks so shutdown gives it a
    bounded grace and it is not garbage-collected mid-flight — the same idiom the annotations
    extension uses.
    """
    states = getattr(app.state, "extension_states", None) or {}
    state = states.get(EXTENSION_ID)
    if state is None or not state.sinks:
        return
    # The server's set when there is one (shutdown then waits on it); a module-level fallback for an
    # app built without the serve lifespan. Either way the reference is held — an unreferenced
    # `create_task` can be garbage-collected mid-flight.
    tracked = state.background_tasks
    if tracked is None:
        tracked = _orphan_tasks
    task = asyncio.create_task(_run_sinks(list(state.sinks), request, principal))
    tracked.add(task)
    task.add_done_callback(tracked.discard)


def feedback(
    *, sinks: Iterable[FeedbackSink] = (), config: dict | None = None, conversation_rating: bool = False
) -> Extension:
    """Return configured ratings and downstream sinks for ``app.use()``.

    ``conversation_rating=True`` offers the owner a 0-5 rating of the whole conversation beside the
    message thumbs (ADR 0287). Off by default, so an existing application changes nothing; it is
    the application's choice, never a console setting, and the routes refuse while it is off."""
    return extension(sinks=tuple(sinks), config=deepcopy(config), conversation_rating=conversation_rating)


def extension(
    *, sinks: Iterable[FeedbackSink] = (), config: dict | None = None, conversation_rating: bool = False
) -> Extension:
    from .router import router

    rating_enabled = bool(conversation_rating)
    configured_sinks = tuple(sinks)
    configured = deepcopy(config or {})
    registrations: dict[str, Any] = {"sinks": list(configured_sinks), "config": configured}

    def _configure(app: Any) -> None:
        registered = getattr(app, _REGISTRY_ATTR, None) or {"sinks": [], "config": {}}
        legacy_config = registered["config"]
        for key in configured.keys() & legacy_config.keys():
            left, right = configured[key], legacy_config[key]
            if isinstance(left, dict) and isinstance(right, dict):
                conflict = any(left[field] != right[field] for field in left.keys() & right.keys())
            else:
                conflict = left != right
            if conflict:
                raise ValueError(f"Conflicting feedback factory and registration for {key!r}")
        registrations["config"] = _merge_over(deepcopy(legacy_config), configured)
        registrations["sinks"] = list(configured_sinks)
        for sink in registered["sinks"]:
            if sink not in registrations["sinks"]:
                registrations["sinks"].append(sink)

    def _config() -> dict:
        merged = _merge_over(_defaults(), registrations["config"])
        # The factory argument is the only switch: a config override cannot announce a rating the
        # routes would then refuse, nor hide one they accept.
        merged["conversation_rating"] = _conversation_rating_announcement(rating_enabled)
        return merged

    @asynccontextmanager
    async def _lifespan(ctx: ServerContext) -> AsyncIterator[FeedbackState]:
        # The sinks are the extension's state, built on entry (rather than at import) so they are
        # per-app; the router reaches them through the state registry (ADR 0256).
        yield FeedbackState(
            sinks=tuple(registrations["sinks"]),
            background_tasks=ctx.background_tasks,
            ratings=enabled_ratings(_config()),
            conversation_rating=rating_enabled,
        )

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(
            routers=[router],
            config=_config,
            configure=_configure,
            lifespan=_lifespan,
            conversation_reads=_FeedbackReads(lambda: rating_enabled),
        ),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = [
    "CONVERSATION_RATING_MAX",
    "CONVERSATION_RATING_MIN",
    "ConversationRatingRequest",
    "ConversationRatingStore",
    "FeedbackCategory",
    "FeedbackRequest",
    "FeedbackSink",
    "FeedbackState",
    "FeedbackStore",
    "Rating",
    "enabled_ratings",
    "extension",
    "feedback",
    "notify_sinks",
    "register",
]
