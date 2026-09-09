"""The JSON Schema subset this feature declares, renders and validates against.

A settings form arrives as the JSON Schema a pydantic model produces — for ragbits v1 that is
literally ``UserSettings(form=SomeModel)``'s ``model_json_schema()``. Realistic settings models are
flat: an object whose ``properties`` are booleans, strings (sometimes with an ``enum``) and numbers.
Flat string lists are also supported, with bounded item and total character counts.
That subset is what the panel renders and what :func:`coerce_values` accepts.

A pydantic ``Enum`` field is in the subset even though its property carries no ``type``: pydantic
emits it as a local ``$ref`` into ``$defs`` (only ``Literal[...]`` inlines), which
:func:`_resolve_ref` folds back in. Anything genuinely outside the subset — nested objects, arrays of non-strings, a
``$ref`` that does not resolve to a supported type — is reported by :func:`unsupported_fields` rather
than dropped, so an app author can see *why* a field never appeared instead of guessing.

**Validation is a trust boundary, not politeness.** These values are client-supplied and end up in
the prompt of a served agent, so the write path takes only fields the form declares, only in the
declared type, and refuses everything else — rather than storing an arbitrary blob because it
happened to be JSON.
"""

from __future__ import annotations

import math
from typing import Any

#: JSON Schema ``type`` values the panel can render and this module can validate.
SUPPORTED_TYPES = frozenset({"boolean", "string", "number", "integer"})

#: Size ceilings for one stored value. Generous for a nickname or a style hint, and far below
#: anything that would meaningfully shift a prompt — the point is that these values are re-read into
#: the agent's context on every turn, so an unbounded one is a recurring cost rather than a one-off.
MAX_SETTING_CHARS = 2048
MAX_SETTING_ITEMS = 128
MAX_SETTING_ABS = 10**12


class SettingsValidationError(ValueError):
    """A submitted payload the declared form does not accept."""


def _properties(form: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    properties = (form or {}).get("properties")
    return properties if isinstance(properties, dict) else {}


_DEFS_PREFIX = "#/$defs/"


def _local_ref(spec: dict[str, Any]) -> str | None:
    """The single local ``$defs`` reference this property is, in either shape pydantic emits.

    A bare ``{"$ref": ...}`` is what pydantic >= 2.9 writes; before that, a field with any sibling
    keyword (``default``, ``title`` — i.e. every realistic settings field) came out as
    ``{"allOf": [{"$ref": ...}], "default": ...}``. Both shapes reach this package, because the
    pydantic version is the *serving application's*, not ours.
    """
    ref = spec.get("$ref")
    if not isinstance(ref, str):
        match spec.get("allOf"):
            case [{"$ref": str() as only_ref}]:
                ref = only_ref
            case _:
                return None
    return ref.removeprefix(_DEFS_PREFIX) if ref.startswith(_DEFS_PREFIX) else None


def _resolve_ref(spec: dict[str, Any], form: dict[str, Any] | None) -> dict[str, Any]:
    """A property spec with its local ``$ref`` folded in; unchanged when there is nothing to fold.

    Pydantic does **not** inline an ``Enum`` field: it emits a reference to ``#/$defs/ResponseStyle``
    and puts the ``enum`` under ``$defs``. Only ``Literal[...]`` inlines. So without this, the most
    common settings field after a checkbox — a choice — has no ``type`` at the property level and
    would be classified as unrenderable, which is exactly what the reference application hit.

    One hop, local refs only: a ``$defs`` entry that is itself a reference, or a remote ``$ref``, is
    left alone and lands in :func:`unsupported_fields`, which is the honest answer for a schema
    outside this subset. The property's own keys (``title``, ``default``) win over the definition's,
    since those are what the field author wrote.
    """
    name = _local_ref(spec)
    if name is None:
        return spec
    defs = (form or {}).get("$defs")
    definition = defs.get(name) if isinstance(defs, dict) else None
    if not isinstance(definition, dict):
        return spec
    return {**definition, **{k: v for k, v in spec.items() if k not in ("$ref", "allOf")}}


def supported_fields(form: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """The declared fields this subset handles, in declaration order, with ``$ref``s resolved.

    The returned specs are the *resolved* ones, so every caller (the panel's payload,
    :func:`coerce_values`) sees an enum's choices without repeating the ``$defs`` lookup.
    """
    resolved = ((name, _resolve_ref(spec, form)) for name, spec in _properties(form).items() if isinstance(spec, dict))
    return {
        name: spec
        for name, spec in resolved
        if spec.get("type") in SUPPORTED_TYPES
        or (
            spec.get("type") == "array"
            and isinstance(spec.get("items"), dict)
            and spec["items"].get("type") == "string"
        )
    }


def unsupported_fields(form: dict[str, Any] | None) -> list[str]:
    """Declared field names outside the subset — surfaced, never silently dropped."""
    supported = supported_fields(form)
    return [name for name in _properties(form) if name not in supported]


def _coerce(name: str, spec: dict[str, Any], value: Any) -> Any:
    """One client-supplied value checked against one declared field. Raises, never repairs.

    ``spec`` is a *resolved* spec (see :func:`supported_fields`), so an enum field carries its
    choices here whether it was written as a ``Literal`` or as a pydantic ``Enum``.
    """
    if spec.get("type") == "array":
        if not isinstance(value, list):
            raise SettingsValidationError(f"{name!r} must be a list of strings")
        if len(value) > MAX_SETTING_ITEMS:
            raise SettingsValidationError(f"{name!r} must have at most {MAX_SETTING_ITEMS} items")
        checked = [_coerce(name, spec["items"], item) for item in value]
        if sum(len(item) for item in checked) > MAX_SETTING_CHARS:
            raise SettingsValidationError(f"{name!r} must total at most {MAX_SETTING_CHARS} characters")
        return checked

    # `bool` is a subclass of `int` in Python, so it has to be excluded explicitly from the numeric
    # branches or True would silently store as the number 1.
    match spec.get("type"):
        case "boolean" if not isinstance(value, bool):
            raise SettingsValidationError(f"{name!r} must be a boolean")
        case "string" if not isinstance(value, str):
            raise SettingsValidationError(f"{name!r} must be a string")
        case "integer" if isinstance(value, bool) or not isinstance(value, int):
            raise SettingsValidationError(f"{name!r} must be an integer")
        case "number" if isinstance(value, bool) or not isinstance(value, int | float):
            raise SettingsValidationError(f"{name!r} must be a number")

    # Enum membership is checked only where the panel renders a select, i.e. a string field
    # (`ui/src/schema.ts` builds `options` for `type === 'string'` alone). Enforcing it on an
    # integer enum too — which this briefly did — refuses a value the panel gave the user no way to
    # constrain, so the only signal is a 422 after they press Save. If the panel learns to render
    # integer enums, widen this in the same change, not before.
    enum = spec.get("enum")
    if spec.get("type") == "string" and isinstance(enum, list) and value not in enum:
        raise SettingsValidationError(f"{name!r} must be one of {enum}")

    # A settings value is read into the agent's context on EVERY turn, so its size is a recurring
    # cost, not a one-off: an unbounded string is permanent storage, permanent tokens, and
    # eventually the context overflow that triggers compaction.
    if isinstance(value, str) and len(value) > MAX_SETTING_CHARS:
        raise SettingsValidationError(f"{name!r} must be at most {MAX_SETTING_CHARS} characters")
    if isinstance(value, int | float) and not isinstance(value, bool):
        # `NaN` has to be refused *before* the range check, because it fails every comparison: both
        # `abs(nan) > MAX` and its negation are False, so the bound below waves it through. It then
        # rides all the way to the response, where Starlette's JSONResponse (`allow_nan=False`)
        # raises rendering it — after the row is already saved. That leaves this endpoint returning
        # 500 on every subsequent GET, so the user cannot open the panel to take the value back out.
        # `±inf` fails the bound honestly and never reached here, but is named the same way.
        #
        # Python's `json` accepts these literals on the way in, so a client really can send one.
        if isinstance(value, float) and not math.isfinite(value):
            raise SettingsValidationError(f"{name!r} must be a finite number")
        if abs(value) > MAX_SETTING_ABS:
            raise SettingsValidationError(f"{name!r} is out of range")
    return value


def salvage_values(form: dict[str, Any] | None, values: dict[str, Any]) -> dict[str, Any]:
    """The subset of ``values`` this form still accepts — field by field, dropping the rest.

    The **read** counterpart to :func:`coerce_values`, and the difference between them is deliberate.
    On the write path an undeclared field means the client and the server disagree about the form,
    which is worth a 422. On the read path the values are already stored and the form may simply
    have moved on since — an app edited its model and redeployed — so the same strictness would
    discard *every* setting a user has over one field that left the form, which is precisely the
    bug this exists to fix. Do not unify the two.

    Silent by design: a stored value the form no longer accepts is expected after a form change, and
    logging it per field per turn would be noise on every turn for every affected user.
    """
    if not isinstance(values, dict):
        return {}
    fields = supported_fields(form)
    salvaged: dict[str, Any] = {}
    for name, value in values.items():
        spec = fields.get(name)
        if spec is None:
            continue
        try:
            salvaged[name] = _coerce(name, spec, value)
        except SettingsValidationError:
            continue
    return salvaged


def coerce_values(form: dict[str, Any] | None, payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` reduced to exactly what ``form`` declares, type-checked.

    A field the form does not declare is an error rather than an ignored extra: it means the client
    and the server disagree about the form, and storing it would let anything at all accumulate in
    a row that is later read into a prompt.

    An omitted field is not an error — the panel submits the whole form, but a partial save is a
    legitimate client and simply leaves that field unset.
    """
    if not isinstance(payload, dict):
        raise SettingsValidationError("settings must be an object")

    fields = supported_fields(form)
    unknown = sorted(set(payload) - set(fields))
    if unknown:
        known = sorted(fields) or ["(the form declares no supported fields)"]
        raise SettingsValidationError(f"unknown setting(s) {unknown}; this form declares {known}")

    return {name: _coerce(name, fields[name], value) for name, value in payload.items()}
