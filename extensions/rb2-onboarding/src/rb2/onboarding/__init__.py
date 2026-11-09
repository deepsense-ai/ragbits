"""First-run guidance for the chat widget — a serve extension (ADR 0149).

Two features, each off until the application declares it:

- **the tour** — a guided walk over the widget's controls, offered unprompted to a person who has not
  finished it; finishing is a per-person milestone kept in ``onboarding/user_milestones``;
- **What's new** — the newest of the application's release notes, one Markdown file per release,
  offered unprompted to a reader coming back after a release.

::

    from rb2.onboarding import onboarding

    app.configure([onboarding(tour=True, release_notes=Path(__file__).parent / "release_notes")])

Installing the distribution contributes the table, the ``/api/onboarding/*`` routes, the
``features.onboarding`` announcement and the widget plugin. Without a declaration the announcement is
empty, the plugin renders nothing and every route answers 404 — an app that never asked pays nothing.
``register(app, ...)`` is the deprecated way to declare it (ADR 0258).
"""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

from rb2.ext import Data, Erasure, Extension, Server, WebSurface

from .release_notes import check_release_notes
from .router import Declared, build_router
from .store import EXTENSION_ID, SCHEMA, erase_tenant

#: Attribute the declaration is parked on. Not a module global: two apps in one process (tests, an
#: embedding host) must not see each other's declarations.
_REGISTRY_ATTR = "_ragbits_onboarding_registration"


def _declare(*, tour: bool, release_notes: str | Path | None) -> Declared | None:
    path = Path(release_notes) if release_notes is not None else None
    if path is not None:
        check_release_notes(path)
    if not tour and path is None:
        return None
    return Declared(tour=tour, release_notes=path)


def register(app: Any, *, tour: bool = False, release_notes: str | Path | None = None) -> None:
    """Deprecated (ADR 0258): configure ``onboarding(...)`` in ``app.configure([...])`` instead."""
    warnings.warn(
        "rb2.onboarding.register(app, ...) is deprecated — configure onboarding(...) in "
        "app.configure([...]) (ADR 0258)",
        DeprecationWarning,
        stacklevel=2,
    )
    _register(app, tour=tour, release_notes=release_notes)


def _register(app: Any, *, tour: bool = False, release_notes: str | Path | None = None) -> None:
    """Declare which first-run features this app serves.

    ``release_notes`` names the directory of notes; every file in it is checked here, so a misnamed
    file or an impossible date fails the app at startup rather than going unseen. Call before
    ``app.fastapi()``: the extension reads the declaration in its ``configure`` hook.
    """
    declared = _declare(tour=tour, release_notes=release_notes)
    if declared is None:
        return
    previous = getattr(app, _REGISTRY_ATTR, None)
    if previous is not None and previous != declared:
        raise ValueError("Conflicting onboarding declarations")
    setattr(app, _REGISTRY_ATTR, declared)


def onboarding(*, tour: bool = False, release_notes: str | Path | None = None) -> Extension:
    """The onboarding feature, configured — hand it to ``app.configure([...])`` (ADR 0258).

    ``tour`` offers the guided tour; ``release_notes`` names the directory of notes, every file of
    which is checked here, so a misnamed file or an impossible date fails the app at startup rather
    than going unseen. With neither, the feature is installed but serves nothing.
    """
    return extension(declared=_declare(tour=tour, release_notes=release_notes))


def extension(*, declared: Declared | None = None) -> Extension:
    state: dict[str, Declared | None] = {"declared": declared}

    def _configure(app: Any) -> None:
        registered = getattr(app, _REGISTRY_ATTR, None)
        if declared is not None and registered is not None and declared != registered:
            raise ValueError("Conflicting onboarding factory and registration")
        state["declared"] = declared or registered

    def _config() -> dict:
        # An installed extension always gets a `features` key, so "off" is an empty payload.
        current = state["declared"]
        if current is None:
            return {}
        return {"tour": current.tour, "release_notes": current.release_notes is not None}

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure(tenant=erase_tenant)),
        server=Server(routers=[build_router(lambda: state["declared"])], config=_config, configure=_configure),
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = ["EXTENSION_ID", "extension", "onboarding", "register"]
