"""A server-declared user settings form — a serve extension.

An application declares a form (a JSON Schema, which is what a pydantic model produces); the chat
UI renders it as a panel; the user's answers are stored per user and handed to every turn as
``settings``. Installing this distribution contributes the ``settings/user_settings`` table, the
``/api/settings`` routes, the ``features.settings`` announcement the panel renders from, and a
``before_turn`` hook that loads the caller's answers onto ``ctx.extras``.

The feature is **off until an application declares a form**::

    from rb2.settings import settings

    app.configure([settings(form=MyPreferences.model_json_schema())])

Without that the announcement is empty, the panel never mounts, and no per-turn read happens —
an app that never asked for settings pays nothing for the extension being installed. Adapters read
the published answers through one seam, ``rb2.core.registration.settings_for``, so a compatibility
layer that already owns a form declaration can mirror it through ``_register`` and change nothing
else. The public :func:`register` is deprecated (ADR 0258).

**Scope: per user, not per conversation** (see ``store``). v1 kept these values in the client and
resent them each request, so the browser was their scope; per user is what reproduces that.
"""

from __future__ import annotations

import logging
import warnings
from copy import deepcopy
from pathlib import Path
from typing import Any

from rb2.db import Database
from rb2.ext import Data, Erasure, Extension, Server, Turn, TurnHooks, WebSurface
from rb2.ext.turn import user_settings

from .schema import SettingsValidationError, salvage_values, supported_fields, unsupported_fields
from .store import EXTENSION_ID, SCHEMA, SettingsStore, erase_tenant

logger = logging.getLogger("serve")


#: Attribute the declaration is parked on. Not a module global: two apps in one process (tests, an
#: embedding host) must not see each other's forms.
_REGISTRY_ATTR = "_ragbits_settings_registration"


def register(app: Any, *, form: dict[str, Any] | None) -> None:
    """Deprecated (ADR 0258): configure ``settings(form=...)`` in ``app.configure([...])`` instead."""
    warnings.warn(
        "rb2.settings.register(app, ...) is deprecated — configure settings(...) in app.configure([...]) (ADR 0258)",
        DeprecationWarning,
        stacklevel=2,
    )
    _register(app, form=form)


def _register(app: Any, *, form: dict[str, Any] | None) -> None:
    """Declare the settings form this app serves.

    Call before ``app.fastapi()``: the extension reads it in its ``configure`` hook, which the
    application runs at build time. Registration-time and order-independent, like
    ``rb2.feedback.feedback(...)`` — an extension must not depend on running before another
    (``rb2.core.extension``).

    ``form=None`` declares nothing, which leaves the feature off.
    """
    if form is None:
        return
    if not isinstance(form, dict):
        raise TypeError(f"settings form must be a JSON Schema object, got {type(form).__name__}")
    previous = getattr(app, _REGISTRY_ATTR, None)
    if previous is not None and previous != form:
        raise ValueError("Conflicting settings forms")
    setattr(app, _REGISTRY_ATTR, deepcopy(form))


class _SettingsHooks(TurnHooks):
    """Loads the caller's stored answers before the turn, for adapters to read.

    ``form`` starts ``None`` and is filled by :func:`_configure`; while it is ``None`` the hook does
    nothing at all, so an app that declares no form pays no read per turn.
    """

    def __init__(self) -> None:
        self.form: dict[str, Any] | None = None

    async def before_turn(self, ctx: Any, db: Database) -> None:
        """Publish this turn's settings: what the user saved, overlaid with what the client sent.

        **Both halves are validated here, and this is the only place the merge happens.** The
        forwarded half arrives as raw client JSON on ``forwardedProps``; merging it over the stored
        values *after* validation — which is what the serve layer used to do — let undeclared keys
        and wrong types reach the agent's prompt through a feature whose own docstring calls itself a
        trust boundary. Forwarded still wins for the run that carries it (a v1-shaped client has
        always round-tripped settings per request); it just no longer wins by skipping the check.

        Validation is per field (:func:`salvage_values`), not all-or-nothing: an app that removes one
        field from its model would otherwise strip *every* setting from every user who saved before
        the change, silently, until they next opened the panel.

        **This method must not raise.** ``app.py``'s hook loop swallows per-hook exceptions, so a
        failure here would leave ``ctx.extras`` unset — which :func:`~rb2.core.registration
        .settings_for` cannot tell apart from "the extension isn't installed", sending it back to the
        raw forwarded values this exists to stop. Hence the read is guarded and the publish is last.
        """
        if self.form is None:
            return
        stored: dict[str, Any] = {}
        principal = ctx.principal
        if principal is not None and principal.user_id:
            try:
                stored = await SettingsStore(db).aload(principal.tenant_key, principal.user_id)
            except Exception:
                logger.exception("could not read stored settings — continuing with the client's values only")
        # Each half is salvaged BEFORE the merge, not after. Merging first would let a malformed
        # forwarded value destroy a perfectly good stored one: the bad override replaces it, then
        # validation drops the field entirely, and the user silently loses a setting they saved
        # because some client sent a typo. Salvaged separately, a bad override is simply ignored and
        # the stored value stands.
        forwarded = salvage_values(self.form, user_settings(ctx.run_input))
        ctx.extras[EXTENSION_ID] = {"values": {**salvage_values(self.form, stored), **forwarded}}


def settings(*, form: dict[str, Any] | None) -> Extension:
    """The settings feature serving ``form`` — hand it to ``app.configure([...])`` (ADR 0131, ADR 0258).
    ``form=None`` leaves the feature installed but off."""
    if form is not None and not isinstance(form, dict):
        raise TypeError("settings form must be a JSON Schema object")
    return extension(form=deepcopy(form))


def extension(*, form: dict[str, Any] | None = None) -> Extension:
    from .router import router

    hooks = _SettingsHooks()

    def _configure(app: Any) -> None:
        registered = getattr(app, _REGISTRY_ATTR, None)
        if form is not None and registered is not None and form != registered:
            raise ValueError("Conflicting settings factory and registration")
        hooks.form = deepcopy(form if form is not None else registered)
        if hooks.form is not None and (skipped := unsupported_fields(hooks.form)):
            logger.warning(
                "settings form declares field(s) this panel cannot render: %s — the panel lists "
                "them as unrendered. Supported: boolean, string (with or without enum), number, "
                "integer, and string lists.",
                ", ".join(skipped),
            )

    def _config() -> dict:
        # An installed extension always gets a `features` key (`build_fastapi_app` builds the map
        # from the resolved set), so "off" cannot be expressed by omitting it — an empty payload is
        # the signal, and the panel mounts only when it sees a `form`.
        #
        # Only the *supported* fields are published: the panel is never handed a field it cannot
        # render, and `unsupported` tells it what to list as unrendered instead.
        if hooks.form is None:
            return {}
        return {
            "form": {**hooks.form, "properties": supported_fields(hooks.form)},
            "unsupported": unsupported_fields(hooks.form),
        }

    return Extension(
        EXTENSION_ID,
        turn=Turn(hooks=hooks),
        data=Data(schema=SCHEMA, erasure=Erasure(tenant=erase_tenant)),
        server=Server(routers=[router], config=_config, configure=_configure),
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = ["EXTENSION_ID", "SettingsValidationError", "extension", "register", "settings"]
