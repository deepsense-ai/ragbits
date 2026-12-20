"""A server-declared user settings form — a serve extension.

An application declares a form (a JSON Schema, which is what a pydantic model produces); the chat
UI renders it as a panel; the user's answers are stored per user and handed to every turn as
``settings``. Installing this distribution contributes the ``settings/user_settings`` table, the
``/api/settings`` routes, the ``features.settings`` announcement the panel renders from, and a
``before_turn`` hook that loads the caller's answers onto ``ctx.extras``.

The feature is **off until an application declares a form**::

    from rb2.settings import settings

    app.configure([settings(form=MyPreferences)])

``form`` is a pydantic model class or the JSON Schema object it produces (a v1 bridge, or a form
written by hand). A handler that annotates ``settings: MyPreferences`` receives a validated model
instead of the dict — that conversion is the core registration's, so it works with either form.

Without a form the payload says ``{"enabled": false}``, the panel stays hidden and no per-turn read happens —
an app that never asked for settings pays nothing for the extension being installed. Adapters read
the published answers through one seam, ``rb2.core.registration.settings_for``, so a compatibility
layer that already owns a form declaration can mirror it through ``_register`` and change nothing
else.

**Scope: per user, not per conversation** (see ``store``). v1 kept these values in the client and
resent them each request, so the browser was their scope; per user is what reproduces that.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from pydantic import BaseModel, RootModel

from rb2.db import Database
from rb2.ext import Data, Erasure, Extension, Server, Turn, TurnHooks, WebSurface
from rb2.ext.turn import user_settings

from .schema import SettingsValidationError, salvage_values, supported_fields, unsupported_fields
from .store import EXTENSION_ID, SCHEMA, SettingsStore, erase_tenant

logger = logging.getLogger("serve")


# Declarations contributed by the Ragbits v1 adapter before extension resolution.
_bridge_settings: WeakKeyDictionary[Any, dict] = WeakKeyDictionary()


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
    previous = _bridge_settings.get(app)
    if previous is not None and previous != form:
        raise ValueError("Conflicting settings forms")
    _bridge_settings[app] = deepcopy(form)


class _SettingsHooks(TurnHooks):
    """Loads the caller's stored answers before the turn, for adapters to read.

    Until :func:`_configure` supplies a form, pass through forwarded values
    without reading the store.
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

        The runtime seeds an empty result when the extension is installed. Preserve
        v1 passthrough for an active extension without a form. An excluded hook
        leaves the empty result in place.
        """
        if self.form is None:
            ctx.extras[EXTENSION_ID] = {"values": user_settings(ctx.run_input)}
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


#: What ``form=`` accepts: a pydantic model class, the JSON Schema object one produces, or ``None``.
_SettingsForm = dict[str, Any] | type[BaseModel] | None


def _form_schema(form: _SettingsForm) -> dict[str, Any] | None:
    """``form`` as the JSON Schema object the panel, validation and storage work from.

    A model class is turned into its ``model_json_schema()`` here, once, so everything downstream
    keeps the one dict shape it always had. A model *instance*, ``BaseModel`` itself or a
    ``RootModel`` (whose schema is not an object of fields) is refused with ``TypeError``.
    """
    if form is None:
        return None
    if isinstance(form, dict):
        return deepcopy(form)
    if (
        isinstance(form, type)
        and issubclass(form, BaseModel)
        and form is not BaseModel
        and not issubclass(form, RootModel)
    ):
        try:
            return form.model_json_schema()
        except Exception as exc:  # pydantic raises its own error types for undescribable fields
            raise ValueError(f"settings form {form.__name__} has no JSON Schema: {exc}") from exc
    hint = " — pass the class, not an instance" if isinstance(form, BaseModel) else ""
    raise TypeError(
        f"settings form must be a pydantic model class or a JSON Schema object, got {type(form).__name__}{hint}"
    )


def settings(*, form: _SettingsForm) -> Extension:
    """The settings feature serving ``form`` — hand it to ``app.configure([...])``.

    ``form`` is a pydantic model class (``settings(form=Preferences)``) or its JSON Schema object.
    ``form=None`` leaves the feature installed but off."""
    return extension(form=form)


def extension(*, form: _SettingsForm = None) -> Extension:
    from .router import router

    form = _form_schema(form)
    hooks = _SettingsHooks()

    def _configure(app: Any) -> None:
        registered = _bridge_settings.get(app)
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
        # Only the *supported* fields are published: the panel is never handed a field it cannot
        # render, and `unsupported` tells it what to list as unrendered instead.
        if hooks.form is None:
            return {"enabled": False}
        return {
            "form": {**hooks.form, "properties": supported_fields(hooks.form)},
            "unsupported": unsupported_fields(hooks.form),
        }

    return Extension(
        EXTENSION_ID,
        # Without a form the dialog is unavailable, but v1 still forwards per-request settings.
        turn=Turn(hooks=hooks, hooks_when_unavailable=True),
        data=Data(schema=SCHEMA, erasure=Erasure(tenant=erase_tenant)),
        server=Server(routers=(router,), config=_config, configure=_configure),
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


__all__ = ["EXTENSION_ID", "SettingsValidationError", "extension", "settings"]
