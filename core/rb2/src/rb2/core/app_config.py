"""A project's app config (ADR 0279): every value the application reads, declared once in code with
its default, and which of them an operator may change from the console while the project runs.

    from typing import Annotated

    import rb2
    from pydantic import Field


    class Config(rb2.AppConfig):
        model: Annotated[str, rb2.Env("PYDANTIC_AI_MODEL")] = "openai:gpt-4o-mini"
        \"\"\"The model the agent runs on.\"\"\"

        welcome_title: Annotated[str, rb2.Editable()] = "Hi there"
        \"\"\"The chat's landing-page title.\"\"\"

        turns_per_hour: Annotated[int, Field(ge=0), rb2.Env("RAGBITS_TURNS_PER_HOUR"), rb2.Editable()] = 120
        \"\"\"Turns one user may start per hour; 0 lifts the cap.\"\"\"

        openai_api_key: Annotated[str | None, rb2.Env("OPENAI_API_KEY"), rb2.Secret()] = None


    config = Config()
    app.set_app_config(config)

A field's value is the first of: the operator's **console value** (an :class:`Editable` field, while
the server runs), the environment variable its :class:`Env` names, its default. A field with no
``Env`` reads nothing from the environment — its default in code is its value until an operator
changes it. A field bound to one of ragbits's own settings is what ragbits reads for that setting while
the server runs (``rb2.config.setting``), so the class can carry every value the project has.

The class is plain Python: a field is read as an attribute (``config.turns_per_hour``), each one is
validated by pydantic against its annotation — at class creation for its default, at construction
for the environment's, on the console's write for an operator's — and a value is never assigned in
code. A :class:`Secret` is never shown to the console and cannot be editable.

Console values live in this module's one table, ``app_config/console_values``, keyed by field name.
The serving side (``rb2.serve.app_config``) loads them when the server starts, re-reads them every
:data:`CONSOLE_VALUE_TTL_S` so an edit made on another instance sharing the database is seen, and
applies one written through this instance at once.
"""

from __future__ import annotations

import ast
import copy
import inspect
import json
import logging
import os
import re
import textwrap
import time
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any, ClassVar

from pydantic import TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from rb2.ext.record import now_utc

from rb2.config import load_env

logger = logging.getLogger(__name__)

#: The id the app config's table and extension are spelled under (ADR 0020).
APP_CONFIG_ID = "app_config"
APP_CONFIG_MODULE = ModuleHandle(APP_CONFIG_ID)
#: ``(name,)`` -> ``{value, updated_at, updated_by}``: an operator's value for one editable field.
CONSOLE_VALUES = APP_CONFIG_MODULE.table("console_values", key=("name",))
SCHEMA = Schema(version=1, tables=[CONSOLE_VALUES])

#: How stale the in-process copy of the console values may grow: an edit made through another
#: instance sharing the database is seen within this; one made through this instance at once.
CONSOLE_VALUE_TTL_S = 5.0

#: A field name the console can address: a public Python identifier, at most 64 characters. The
#: launcher refuses any other path segment before it mints a token.
FIELD_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_MISSING: Any = object()


class AppConfigError(ValueError):
    """A value the app config cannot take: a malformed environment variable, a missing required
    value, or an operator's value its field refuses."""


@dataclass(frozen=True)
class Env:
    """Read this field from the environment variable ``name`` when it is set (a ``.env`` included).

    Binding one of ragbits's own settings (``RAGBITS_TURNS_PER_HOUR``) makes the field what ragbits reads
    for it while the server runs. An empty value reads as unset.
    """

    name: str

    def __post_init__(self) -> None:
        if not _ENV_NAME_RE.fullmatch(self.name):
            raise ValueError(f"Env({self.name!r}) is not an environment variable name")


@dataclass(frozen=True)
class Editable:
    """Let an operator change this field from the console's App config page while the project runs.

    The console value wins over the environment and the default until it is reset. Code that reads
    the field when it needs it sees the change within seconds; a value read once at boot — handed to
    an extension's factory, say — keeps the one it was given until the next restart.
    """


@dataclass(frozen=True)
class Secret:
    """Never show this field's value to the console — an API key, a token. A secret is set through
    the environment and cannot also be :class:`Editable`."""


@dataclass(frozen=True)
class ConfigField:
    """One field of an app config class, as its annotation and markers declare it."""

    name: str
    annotation: Any
    default: Any
    env: str | None
    editable: bool
    secret: bool
    description: str
    adapter: TypeAdapter[Any]

    @property
    def required(self) -> bool:
        return self.default is _MISSING

    @property
    def label(self) -> str:
        return self.name.replace("_", " ").strip().capitalize()

    def validate(self, value: Any) -> Any:
        return self.adapter.validate_python(value)

    def parse_env(self, raw: str) -> Any:
        """The environment's string as this field's type: pydantic's lax coercion first (``"120"``,
        ``"true"``), then JSON for a structured type (``'["a", "b"]'``)."""
        try:
            return self.adapter.validate_python(raw)
        except ValidationError as first:
            try:
                return self.adapter.validate_json(raw)
            except ValidationError:
                shown = "a value" if self.secret else repr(raw)
                raise AppConfigError(f"{self.env}={shown} is not a valid {self.name}: {_first_error(first)}") from None

    def dump(self, value: Any) -> Any:
        """``value`` as JSON-able data — what the table stores and the console reads."""
        try:
            return self.adapter.dump_python(value, mode="json")
        except Exception:  # noqa: BLE001 — an exotic type still lists, as text
            return str(value)

    def json_schema(self) -> dict[str, Any]:
        try:
            schema = self.adapter.json_schema()
        except Exception:  # noqa: BLE001 — a type pydantic cannot describe is still a field
            return {}
        schema.pop("default", None)
        return schema


@dataclass(frozen=True)
class ConsoleValue:
    """An operator's value for one editable field, and who set it when."""

    value: Any
    updated_at: datetime | None = None
    updated_by: str | None = None


class _FieldValue:
    """The descriptor a declared field becomes: an instance reads its current value, the class reads
    the field's :class:`ConfigField`, and nothing assigns one."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __get__(self, instance: AppConfig | None, owner: type[AppConfig]) -> Any:
        if instance is None:
            return owner.__app_config_fields__[self.name]
        console = instance.__dict__["_console"]
        if self.name in console:
            return console[self.name].value
        return instance.__dict__["_base"][self.name]

    def __set__(self, instance: AppConfig, value: Any) -> None:
        raise AttributeError(
            f"{type(instance).__name__}.{self.name} is read-only: change its default in code, its "
            "environment variable, or — for an editable field — its value in the console"
        )


class AppConfig:
    """The base of a project's app config class. See the module docstring."""

    __app_config_fields__: ClassVar[dict[str, ConfigField]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.__app_config_fields__ = _collect_fields(cls)
        for name in cls.__app_config_fields__:
            setattr(cls, name, _FieldValue(name))

    def __init__(self, **values: Any) -> None:
        """Resolve every field: a keyword here (a test's, say), else the environment, else the
        default. A malformed environment value or a missing required one fails here, at boot."""
        fields = type(self).__app_config_fields__
        unknown = sorted(set(values) - set(fields))
        if unknown:
            raise TypeError(f"{type(self).__name__} has no field(s) {', '.join(unknown)}")
        load_env()
        base: dict[str, Any] = {}
        sources: dict[str, str] = {}
        for field in fields.values():
            raw = os.environ.get(field.env, "") if field.env else ""
            if field.name in values:
                try:
                    base[field.name] = field.validate(values[field.name])
                except ValidationError as error:
                    raise AppConfigError(f"{field.name}: {_first_error(error)}") from None
                sources[field.name] = "argument"
            elif raw.strip():
                base[field.name] = field.parse_env(raw)
                sources[field.name] = "environment"
            elif not field.required:
                base[field.name] = copy.deepcopy(field.default)
                sources[field.name] = "default"
            else:
                where = f"set {field.env}" if field.env else "give it a default"
                raise AppConfigError(f"{type(self).__name__}.{field.name} has no value: {where}")
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_sources", sources)
        object.__setattr__(self, "_console", {})
        object.__setattr__(self, "_loaded_at", None)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in type(self).__app_config_fields__:
            _FieldValue(name).__set__(self, value)
        raise AttributeError(f"{type(self).__name__} has no field {name!r}, and its values are read-only")

    def __repr__(self) -> str:
        shown = ", ".join(
            f"{field.name}={'***' if field.secret else repr(getattr(self, field.name))}"
            for field in type(self).__app_config_fields__.values()
        )
        return f"{type(self).__name__}({shown})"


# --- reading a class ---------------------------------------------------------------------------


def _collect_fields(cls: type[AppConfig]) -> dict[str, ConfigField]:
    fields: dict[str, ConfigField] = {}
    for base in reversed(cls.__mro__[1:]):
        fields.update(getattr(base, "__app_config_fields__", {}) if issubclass(base, AppConfig) else {})
    own = inspect.get_annotations(cls)
    hints = typing.get_type_hints(cls, include_extras=True) if own else {}
    docs = _attribute_docstrings(cls)
    for name in own:
        if name.startswith("_"):
            continue
        hint = hints[name]
        if typing.get_origin(hint) is ClassVar:
            continue
        if not FIELD_NAME_RE.fullmatch(name):
            raise TypeError(f"{cls.__name__}.{name}: a field name is a public identifier of at most 64 characters")
        fields[name] = _field(cls, name, hint, cls.__dict__.get(name, _MISSING), docs.get(name, ""))
    # A subclass may give an inherited field a new default without restating its annotation.
    for name, field in list(fields.items()):
        if name not in own and name in cls.__dict__ and not isinstance(cls.__dict__[name], _FieldValue):
            fields[name] = _field(cls, name, field.annotation, cls.__dict__[name], field.description, inherited=field)
    return fields


def _field(
    cls: type, name: str, hint: Any, default: Any, doc: str, *, inherited: ConfigField | None = None
) -> ConfigField:
    env, editable, secret, description = None, False, False, doc
    annotation = hint
    if inherited is not None:
        env, editable, secret = inherited.env, inherited.editable, inherited.secret
    elif typing.get_origin(hint) is Annotated:
        base, *metadata = typing.get_args(hint)
        rest = []
        for item in metadata:
            if isinstance(item, Env):
                env = item.name
            elif isinstance(item, Editable) or item is Editable:
                editable = True
            elif isinstance(item, Secret) or item is Secret:
                secret = True
            else:
                if isinstance(item, FieldInfo) and item.description and not description:
                    description = item.description
                rest.append(item)
        annotation = Annotated[(base, *rest)] if rest else base  # type: ignore[valid-type]
    if secret and editable:
        raise TypeError(f"{cls.__name__}.{name} is both Secret and Editable: a secret is set through the environment")
    adapter: TypeAdapter[Any] = TypeAdapter(annotation)
    if default is not _MISSING:
        try:
            default = adapter.validate_python(default)
        except ValidationError as error:
            raise TypeError(f"{cls.__name__}.{name}: the default is not valid: {_first_error(error)}") from None
    return ConfigField(
        name=name,
        annotation=annotation,
        default=default,
        env=env,
        editable=editable,
        secret=secret,
        description=description,
        adapter=adapter,
    )


def _attribute_docstrings(cls: type) -> dict[str, str]:
    """``{field: docstring}`` from the string literal under each field, read from the class's source.
    Best effort: a class whose source is not on disk has none."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(cls)))
    except (OSError, TypeError, SyntaxError):
        return {}
    body = next((node.body for node in tree.body if isinstance(node, ast.ClassDef)), [])
    docs: dict[str, str] = {}
    for node, following in zip(body, body[1:]):
        target = node.target if isinstance(node, ast.AnnAssign) else None
        if (
            isinstance(target, ast.Name)
            and isinstance(following, ast.Expr)
            and isinstance(following.value, ast.Constant)
            and isinstance(following.value.value, str)
        ):
            docs[target.id] = inspect.cleandoc(following.value.value)
    return docs


def _first_error(error: ValidationError) -> str:
    errors = error.errors(include_url=False, include_input=False)
    return errors[0]["msg"] if errors else str(error)


# --- one config, as the server and the console use it ------------------------------------------


def fields_of(config: AppConfig) -> Mapping[str, ConfigField]:
    return type(config).__app_config_fields__


def describe(config: AppConfig) -> list[dict[str, Any]]:
    """Every field as the console lists it: what it is, its value and where that came from. A
    secret says only whether it is set."""
    described = []
    console: dict[str, ConsoleValue] = config.__dict__["_console"]
    for field in fields_of(config).values():
        value = getattr(config, field.name)
        entry: dict[str, Any] = {
            "name": field.name,
            "label": field.label,
            "description": field.description,
            "schema": field.json_schema(),
            "env": field.env,
            "editable": field.editable,
            "secret": field.secret,
            "source": "console" if field.name in console else config.__dict__["_sources"][field.name],
            "set": value is not None,
            "value": None if field.secret else field.dump(value),
            "default": None if field.secret or field.required else field.dump(field.default),
            "updated_at": None,
            "updated_by": None,
        }
        if field.name in console:
            stamp = console[field.name]
            entry["updated_at"] = stamp.updated_at.isoformat() if stamp.updated_at is not None else None
            entry["updated_by"] = stamp.updated_by
        described.append(entry)
    return described


def describe_field(config: AppConfig, name: str) -> dict[str, Any]:
    return next(entry for entry in describe(config) if entry["name"] == name)


def setting_source(config: AppConfig) -> Callable[[str], str | None]:
    """What ``rb2.config.setting`` asks while the server runs: the value of the field bound to an
    environment variable's name, as the text the environment would have carried."""
    bound = {field.env: field.name for field in fields_of(config).values() if field.env}

    def source(env_name: str) -> str | None:
        name = bound.get(env_name)
        if name is None:
            return None
        value = getattr(config, name)
        if value is None:
            return None
        dumped = fields_of(config)[name].dump(value)
        if isinstance(dumped, bool):
            return "true" if dumped else "false"
        if isinstance(dumped, (dict, list)):
            return json.dumps(dumped)
        return str(dumped)

    return source


class UnknownField(KeyError):
    """No field of the app config has this name."""


class NotEditable(ValueError):
    """The field exists but is not :class:`Editable`."""


def editable_field(config: AppConfig, name: str) -> ConfigField:
    field = fields_of(config).get(name)
    if field is None:
        raise UnknownField(name)
    if not field.editable:
        raise NotEditable(name)
    return field


async def reload(config: AppConfig, db: Database, *, clock: Callable[[], float] | None = None) -> None:
    """Re-read the console values from the table. A stored value its field now refuses — the class
    changed under it — is skipped with a warning, and the field falls back to the environment or its
    default; a row for a field the class no longer has is ignored."""

    def read(view: ReadView) -> dict[str, dict]:
        return {key[0]: value for key, value in view.prefix(CONSOLE_VALUES)}

    rows = await db.aread(read)
    console: dict[str, ConsoleValue] = {}
    for name, row in rows.items():
        field = fields_of(config).get(name)
        if field is None or not field.editable:
            continue
        try:
            value = field.validate(row.get("value"))
        except ValidationError as error:
            logger.warning("ignoring the console value of %s: %s", name, _first_error(error))
            continue
        console[name] = ConsoleValue(value, row.get("updated_at"), row.get("updated_by"))
    object.__setattr__(config, "_console", console)
    object.__setattr__(config, "_loaded_at", (clock or time.monotonic)())


async def refresh(config: AppConfig, db: Database, *, clock: Callable[[], float] | None = None) -> None:
    """:func:`reload` when the in-process copy is older than :data:`CONSOLE_VALUE_TTL_S`."""
    now = (clock or time.monotonic)()
    loaded_at = config.__dict__["_loaded_at"]
    if loaded_at is None or now - loaded_at >= CONSOLE_VALUE_TTL_S:
        await reload(config, db, clock=clock)


async def set_console_value(config: AppConfig, db: Database, name: str, value: Any, *, by: str | None) -> ConsoleValue:
    """Record an operator's value for one editable field and apply it here at once."""
    field = editable_field(config, name)
    try:
        validated = field.validate(value)
    except ValidationError as error:
        raise AppConfigError(f"{name}: {_first_error(error)}") from None
    stamp = ConsoleValue(validated, datetime.now(timezone.utc), by)
    row = {"value": field.dump(validated), "updated_at": stamp.updated_at, "updated_by": by}

    def write(txn: WriteView) -> None:
        txn.put(CONSOLE_VALUES, (name,), row)

    await db.awrite(write, APP_CONFIG_ID, replicate=False)
    object.__setattr__(config, "_console", {**config.__dict__["_console"], name: stamp})
    return stamp


async def clear_console_value(config: AppConfig, db: Database, name: str) -> None:
    """Forget an operator's value: the field is back to its environment variable or its default."""
    editable_field(config, name)

    def write(txn: WriteView) -> None:
        txn.delete(CONSOLE_VALUES, (name,))

    await db.awrite(write, APP_CONFIG_ID, replicate=False)
    object.__setattr__(config, "_console", {k: v for k, v in config.__dict__["_console"].items() if k != name})
