"""The planner: a plan canvas beside the chat for a larger piece of work, one conversation per workstream.

The model makes a **plan** when the person wants to plan something with several distinct parts —
a trip's flights, hotels, transport, visas — with one **workstream** per bigger chunk. The plan
opens as a canvas in the chat's ``dock`` slot. From the canvas the person starts a dedicated
conversation per workstream, optionally run by an application-declared **specialist**; whatever that
conversation finds it writes back as the workstream's **findings**, and the plan's home conversation
keeps the overall summary. See :mod:`rb2.planner.model` for the words.

Installed, it is **off**: its tables, erasure and web plugin are there, but no agent is offered its
tools, so installing it changes no application's turns. An application turns it on with
``app.use(rb2.planner.planner(specialists=[...]))``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path

from rb2.ext import WEB_CHANNEL_ID, Data, Erasure, Extension, Server, Turn, WebSurface

from .capability import PLAN_EVENT, PlannerCapability, PlannerTools
from .hooks import PlannerHooks
from .model import Specialist, WorkstreamDraft
from .router import router
from .store import EXTENSION_ID, SCHEMA, PlanStore, dependents, erase_conversation, erase_tenant

_SPECIALIST_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}\Z")


def planner(
    *,
    specialists: Iterable[Specialist] = (),
    channels: Iterable[str] | None = (WEB_CHANNEL_ID,),
) -> Extension:
    """The planner, on: ``app.use(planner(specialists=[...]))``.

    ``specialists`` are the experts a workstream conversation can be run by, offered to the model in
    the order given. ``channels`` are the channels whose turns get the planner's tools — by default
    the web chat only, the one channel with a canvas to show the plan in; ``None`` offers them
    everywhere.
    """
    offered = tuple(specialists)
    seen: set[str] = set()
    for specialist in offered:
        if not _SPECIALIST_ID.fullmatch(specialist.id):
            raise ValueError(f"planner: specialist id {specialist.id!r} is not [a-z0-9][a-z0-9_-]*")
        if specialist.id in seen:
            raise ValueError(f"planner: duplicate specialist {specialist.id!r}")
        seen.add(specialist.id)
    return _build(
        {s.id: s for s in offered},
        turn=Turn(
            hooks=PlannerHooks(),
            capability=PlannerCapability(offered, channels=None if channels is None else frozenset(channels)),
        ),
        config=lambda: {"enabled": True, "specialists": [s.wire() for s in offered]},
    )


def extension() -> Extension:
    """The entry point: installed but off — no tools, no hooks, ``features.planner.enabled`` false.

    The tables, erasure and web plugin stay, so plans an application made before it turned the
    planner off are still erased with their conversations.
    """
    return _build({}, turn=None, config=lambda: {"enabled": False, "specialists": []})


def _build(specialists: dict[str, Specialist], *, turn: Turn | None, config: Callable[[], dict]) -> Extension:
    return Extension(
        EXTENSION_ID,
        turn=turn,
        data=Data(
            schema=SCHEMA,
            erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant, dependents=dependents),
        ),
        server=Server(routers=[router(specialists)], config=config),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = [
    "PLAN_EVENT",
    "PlanStore",
    "PlannerTools",
    "Specialist",
    "WorkstreamDraft",
    "extension",
    "planner",
]
