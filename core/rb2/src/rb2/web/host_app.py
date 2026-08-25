"""Where the web channel's host app — the stock chat SPA — lives, for ``ragbits-ui build``.

The host app is declared, not hardcoded (ADR 0034): the channel that serves an SPA is the one
that knows where its source is, and :func:`host_app_dir` is what :class:`~rb2.core.channel.Channel`
``app_dir`` carries. Two places it can be, and they never both apply:

- **the copy this distribution ships** (:data:`SHIPPED_APP`, put there by ``hatch_build.py``): the
  stock app and the three packages it compiles, as one npm workspace. This is what lets an agent
  image build a frontend with no ragbits checkout anywhere. An editable install carries none —
  and wants none, since the checkout it points at is the tree being edited;
- **the surrounding checkout** (``channels/web/apps/chat``, found by walking up from the current
  directory), which a developer builds in place.

``RAGBITS_UI_APP`` overrides both — an explicit path to the app to build.

The checkout's app stays inside ``channels/web/``: npm resolves ``workspaces`` only below the workspace
root (a ``../`` member is silently ignored), so the app that ``@ragbits/*`` compile into must sit
beside them. The wheel's copy is where it lives under this channel.
"""

from __future__ import annotations

import os
from pathlib import Path

#: Where a built distribution puts the app workspace it carries (``hatch_build.py`` puts it
#: there). A module constant so a test can point it somewhere real without building a wheel.
SHIPPED_APP = Path(__file__).parent / "_app"

#: The host app's path inside its npm workspace — the same in the shipped copy and the checkout.
APP_IN_WORKSPACE = Path("apps") / "chat"


def shipped_app_dir() -> Path | None:
    """The app this distribution carries, or ``None`` when it carries none."""
    app = SHIPPED_APP / APP_IN_WORKSPACE
    return app if (app / "package.json").is_file() else None


def checkout_app_dir(start: Path | None = None) -> Path | None:
    """The dev checkout's ``channels/web/apps/chat``, found by walking up from ``start`` (the current
    directory). ``None`` outside a checkout."""
    start = start or Path.cwd()
    for base in (start, *start.parents):
        candidate = base / "channels" / "web" / APP_IN_WORKSPACE
        if (candidate / "package.json").is_file():
            return candidate
    return None


def host_app_dir() -> Path | None:
    """The host SPA source the web channel declares: ``RAGBITS_UI_APP``, the shipped copy, or the
    checkout — ``None`` when there is none to declare (a headless install outside a checkout)."""
    if env := os.environ.get("RAGBITS_UI_APP"):
        return Path(env)
    return shipped_app_dir() or checkout_app_dir()


__all__ = ["APP_IN_WORKSPACE", "SHIPPED_APP", "checkout_app_dir", "host_app_dir", "shipped_app_dir"]
