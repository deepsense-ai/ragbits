"""Breakdowns: a larger piece of work broken into smaller ones, on a canvas beside the chat.

A **breakdown** has a goal, a running summary and one **section** per smaller piece (a trip's
flights, hotels, transport, visas). It opens as a canvas in the chat's ``dock`` slot; the
conversation it was made in fills the sections, the person edits them on the canvas, and a section
that needs more gets a **deep dive** — a child conversation, nested under the breakdown's home in the
sidebar, that writes back into the section. See :mod:`rb2.breakdown.model` for the words.

An application chooses how sections are decided and who may start a breakdown:

```python
from pydantic import BaseModel
from rb2.breakdown import Section, Template, breakdown

class Flight(BaseModel):
    carrier: str
    price_eur: float

app.configure([
    breakdown(
        free="both",                      # the model decides the sections; model or /breakdown starts one
        templates=[
            Template(
                id="trip",
                title="Trip",
                description="Planning a trip with travel, stays and paperwork",
                invocation="user",        # only the person, with /breakdown trip ...
                sections=(
                    Section(id="flights", title="Flights", schema=Flight, widget="trip.flights"),
                    Section(id="stays", title="Stays", brief="Where to sleep each night"),
                ),
            )
        ],
    ),
])
```

Installed, it is **off**: its tables, erasure and web plugin are there, but no agent is offered its
tools and `/breakdown` is not offered, so installing it changes no application's turns.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

from rb2.ext import WEB_CHANNEL_ID, Data, Erasure, Extension, Server, Turn, WebSurface

from .capability import BREAKDOWN_EVENT, BreakdownCapability, BreakdownTools, slash_command
from .hooks import BreakdownHooks
from .model import INVOCATIONS, Catalog, Invocation, Section, SectionDraft, Specialist, Template, check_id
from .router import router
from .store import EXTENSION_ID, SCHEMA, BreakdownStore, dependents, erase_conversation, erase_tenant


def breakdown(
    *,
    free: Invocation | None = "both",
    templates: Iterable[Template] = (),
    specialists: Iterable[Specialist] = (),
    channels: Iterable[str] | None = (WEB_CHANNEL_ID,),
) -> Extension:
    """Breakdowns, on: ``app.configure([breakdown(templates=[...], specialists=[...])])``.

    ``free`` is who may start a breakdown whose sections the model decides — ``"agent"``, ``"user"``
    (the ``/breakdown`` command only), ``"both"`` — or ``None`` for templates only. ``templates`` are
    the application's fixed kinds of breakdown, each with its own ``invocation``. ``specialists`` are
    the experts a deep dive can be run by. ``channels`` are the channels whose turns get the tools —
    by default the web chat only, the one channel with a canvas; ``None`` offers them everywhere.
    """
    catalog = _catalog(free, tuple(templates), tuple(specialists))
    if catalog.free is None and not catalog.templates:
        raise ValueError("breakdown: offer free breakdowns, at least one template, or both")
    return _build(
        catalog,
        turn=Turn(
            hooks=BreakdownHooks(),
            capability=BreakdownCapability(catalog, channels=None if channels is None else frozenset(channels)),
        ),
        config=lambda: {
            "enabled": True,
            "free": catalog.free,
            "templates": [t.wire() for t in catalog.templates.values()],
            "specialists": [s.wire() for s in catalog.specialists.values()],
            # The composer's `/breakdown` entry, which the web plugin contributes (ADR 0126).
            "command": slash_command(catalog),
        },
    )


def extension() -> Extension:
    """The entry point: installed but off — no tools, hooks or ``/breakdown``, ``features.breakdown.enabled`` false.

    The tables, erasure and web plugin stay, so breakdowns an application made before it turned them
    off are still erased with their conversations.
    """
    return _build(
        Catalog(free=None),
        turn=None,
        config=lambda: {"enabled": False, "free": None, "templates": [], "specialists": [], "command": None},
    )


def _catalog(free: Invocation | None, templates: tuple[Template, ...], specialists: tuple[Specialist, ...]) -> Catalog:
    if free is not None and free not in INVOCATIONS:
        raise ValueError(f"breakdown: free must be one of {', '.join(INVOCATIONS)} or None, not {free!r}")
    by_specialist: dict[str, Specialist] = {}
    for specialist in specialists:
        check_id("specialist", specialist.id)
        if specialist.id in by_specialist:
            raise ValueError(f"breakdown: duplicate specialist {specialist.id!r}")
        by_specialist[specialist.id] = specialist
    by_template: dict[str, Template] = {}
    for template in templates:
        check_id("template", template.id)
        if template.id in by_template:
            raise ValueError(f"breakdown: duplicate template {template.id!r}")
        if template.invocation not in INVOCATIONS:
            raise ValueError(f"breakdown: template {template.id!r} invocation must be one of {', '.join(INVOCATIONS)}")
        if not template.sections:
            raise ValueError(f"breakdown: template {template.id!r} has no sections")
        keys: set[str] = set()
        for spec in template.sections:
            check_id(f"template {template.id!r} section", spec.id)
            if spec.id in keys:
                raise ValueError(f"breakdown: template {template.id!r} repeats section {spec.id!r}")
            keys.add(spec.id)
            if spec.specialist and spec.specialist not in by_specialist:
                raise ValueError(
                    f"breakdown: template {template.id!r} section {spec.id!r} "
                    f"names unknown specialist {spec.specialist!r}"
                )
            if spec.widget and spec.schema is None:
                raise ValueError(
                    f"breakdown: template {template.id!r} section {spec.id!r} has a widget but no schema to render"
                )
        by_template[template.id] = template
    return Catalog(free=free, templates=by_template, specialists=by_specialist)


def _build(catalog: Catalog, *, turn: Turn | None, config: Callable[[], dict]) -> Extension:
    return Extension(
        EXTENSION_ID,
        turn=turn,
        data=Data(
            schema=SCHEMA,
            erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant, dependents=dependents),
        ),
        server=Server(routers=[router(catalog)], config=config),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = [
    "BREAKDOWN_EVENT",
    "BreakdownStore",
    "BreakdownTools",
    "Section",
    "SectionDraft",
    "Specialist",
    "Template",
    "breakdown",
    "extension",
]
