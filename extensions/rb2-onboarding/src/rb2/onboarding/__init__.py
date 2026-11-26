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
"""

from __future__ import annotations

from pathlib import Path

from rb2.ext import Data, Erasure, Extension, Server, WebSurface

from .release_notes import check_release_notes
from .router import Declared, build_router
from .store import EXTENSION_ID, SCHEMA, erase_tenant


def _declare(*, tour: bool, release_notes: str | Path | None) -> Declared | None:
    path = Path(release_notes) if release_notes is not None else None
    if path is not None:
        check_release_notes(path)
    if not tour and path is None:
        return None
    return Declared(tour=tour, release_notes=path)


def onboarding(*, tour: bool = False, release_notes: str | Path | None = None) -> Extension:
    """The onboarding feature, configured — hand it to ``app.configure([...])`` (ADR 0258).

    ``tour`` offers the guided tour; ``release_notes`` names the directory of notes, every file of
    which is checked here, so a misnamed file or an impossible date fails the app at startup rather
    than going unseen. With neither, the feature is installed but serves nothing.
    """
    return extension(declared=_declare(tour=tour, release_notes=release_notes))


def extension(*, declared: Declared | None = None) -> Extension:
    def _config() -> dict:
        # An installed extension always gets a `features` key, so "off" is an empty payload.
        if declared is None:
            return {}
        return {"tour": declared.tour, "release_notes": declared.release_notes is not None}

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure(tenant=erase_tenant)),
        server=Server(routers=[build_router(lambda: declared)], config=_config),
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = ["EXTENSION_ID", "extension", "onboarding"]
