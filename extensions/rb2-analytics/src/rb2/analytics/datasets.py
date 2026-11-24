"""Application datasets: typed descriptors the console renders, and the providers that answer them.

The native read model (:mod:`.scan`) knows one domain — conversations, turns, annotations. An
application usually has others: orders, tickets, a warehouse table of past channel traffic. Rather
than teach the launcher and console each new payload, an application **describes** a dataset and
**supplies a provider**; the library validates both and serves them through two fixed operations
(:mod:`.dataset_router`)::

    from rb2.analytics import Column, Dataset, DatasetResult, DefaultPanel, analytics

    def orders(query, context):
        rows = [row for row in load_orders() if query.matches(row)]
        return DatasetResult(rows=rows[: query.limit], truncated=len(rows) > query.limit)

    app.use(analytics(datasets=[
        Dataset(
            id="shop.orders",
            title="Orders",
            columns=[Column("placed_at", "datetime", role="time"), Column("total", "float", role="value")],
            panels=[DefaultPanel(id="revenue", title="Revenue per day", plugin="Y Line",
                                 columns=("total",), time_bucket=TimeBucket("placed_at", "D"))],
            provider=orders,
        ),
    ]))

**What crosses to the browser is data only.** A descriptor is ids, titles, column types, semantic
roles, the filters the provider accepts, limits and declarative default panels. The provider stays
in this process; no import string, URL, SQL or expression source travels. A default panel names a
time bucket by column and unit, and the console turns that into its pivot engine's own expression —
the descriptor never carries expression text.

**Every rule is checked twice, on purpose.** A definition is validated when the application builds
(:class:`DatasetDefinitionError` names the dataset and the problem), and a provider's answer is
validated on every call (:func:`normalize_result`): a row with an undeclared column or a value of the
wrong type is a provider bug, reported as one, never passed to a pivot engine that would silently
coerce it.
"""

from __future__ import annotations

import inspect
import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Literal, get_args

#: The descriptor document's version. The console refuses any other, naming it, rather than
#: guessing at a shape a newer library defined.
SCHEMA_VERSION = 1

#: ``namespace.name`` — at least one dot, so an application dataset can never collide with the
#: native tables (``conversations``, ``turns``…) or the compatibility ones (``business_turns``…)
#: that saved layouts already name.
DATASET_ID = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,2}")
#: A column, metric or panel name: what a pivot engine and a saved layout can both carry verbatim.
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
PANEL_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
#: A panel id an older page saved: what an application maps onto a default panel so a saved layout
#: keeps its fallback configuration. Printable, bounded, and never a path or expression.
LEGACY_PANEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}")

MAX_DATASETS = 32
MAX_COLUMNS = 128
MAX_PANELS = 32
MAX_METRICS = 32
MAX_FILTERS = 16
MAX_FILTER_VALUES = 100
MAX_STRING_VALUE = 1024
MAX_TITLE = 160
MAX_DESCRIPTION = 2000
MAX_LEGACY_IDS = 8
#: What one layout import may carry: a saved dashboard is at most this many panels, each config a
#: bounded JSON object — the same bounds the launcher's layout store holds panels to.
MAX_IMPORTED_PANELS = 50
MAX_IMPORTED_CONFIG_BYTES = 64 * 1024
#: The hard ceiling a dataset's own ``max_limit`` may not exceed — the native read model's.
ROW_CEILING = 100_000
#: Kept below the launcher's relay budget for a dataset read (`DATASET_TIMEOUT`), grace included.
DEADLINE_CEILING = 30.0

ColumnType = Literal["string", "integer", "float", "boolean", "datetime"]
#: What a column *means*, for the console's defaults and links. ``conversation_tenant`` and
#: ``conversation_id`` come as a pair: together they name a conversation the console may open.
ColumnRole = Literal["time", "value", "category", "identifier", "conversation_tenant", "conversation_id"]
#: Server-side filters a provider accepts. Deliberately small: equality, membership, a half-open
#: range. Anything richer is a pivot filter over the returned rows, in the browser.
FilterOp = Literal["eq", "in", "gte", "lt"]
MetricFormat = Literal["number", "currency_usd", "percent", "duration_ms"]
Plugin = Literal["Datagrid", "Y Bar", "X Bar", "Y Line", "Y Area", "Y Scatter", "X/Y Scatter", "Treemap", "Sunburst"]
Aggregate = Literal["sum", "count", "avg", "min", "max", "last", "distinct count"]
BucketUnit = Literal["m", "h", "D", "W", "M", "Y"]
PanelFilterOp = Literal["==", "!=", ">", ">=", "<", "<=", "contains", "is null", "is not null"]

_ORDERED_TYPES = frozenset({"integer", "float", "datetime"})


class DatasetDefinitionError(ValueError):
    """An application's dataset definition is invalid. Raised at build, never at request time."""


class DatasetQueryError(ValueError):
    """A query names something the dataset does not offer. Answered as ``422``."""


class DatasetAccessDenied(Exception):  # noqa: N818 — reads as the outcome a provider raises
    """Raised by a provider to refuse this operator. Answered as ``403``.

    The launcher has already checked the operator's permission and signed the call; this is how an
    application adds a *stricter* rule of its own. It can narrow access, never widen it.
    """


class ProviderContractError(Exception):
    """A provider answered outside its dataset's declaration. A provider bug, not empty data."""


def _fail(dataset: str, message: str) -> DatasetDefinitionError:
    return DatasetDefinitionError(f"analytics dataset {dataset!r}: {message}")


def _text(dataset: str, what: str, value: object, limit: int, *, required: bool = True) -> None:
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > limit:
        raise _fail(dataset, f"{what} must be a string of at most {limit} characters")


@dataclass(frozen=True)
class Column:
    name: str
    type: ColumnType
    title: str | None = None
    role: ColumnRole | None = None
    description: str = ""
    #: Which server-side filter operators the provider accepts on this column.
    filters: tuple[FilterOp, ...] = ()

    def descriptor(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "title": self.title or self.name,
            "role": self.role,
            "description": self.description,
            "filters": list(self.filters),
        }


@dataclass(frozen=True)
class Metric:
    """A domain total the provider computes over the *population*, not over the returned rows.

    Declared so the console can label and format it; the value arrives in
    :attr:`DatasetResult.metrics`. A total derived in the browser from a truncated table would
    describe a sample as if it were everything — the reason the native summary is server-side too.
    """

    id: str
    title: str
    format: MetricFormat = "number"
    description: str = ""

    def descriptor(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "format": self.format, "description": self.description}


@dataclass(frozen=True)
class TimeBucket:
    """Group a datetime column by a calendar unit, exposed to the panel under ``name``."""

    column: str
    unit: BucketUnit = "D"
    name: str = "bucket"


@dataclass(frozen=True)
class DefaultPanel:
    """One panel a fresh dashboard opens with, stated declaratively."""

    id: str
    title: str
    plugin: Plugin = "Datagrid"
    columns: tuple[str, ...] = ()
    group_by: tuple[str, ...] = ()
    split_by: tuple[str, ...] = ()
    aggregates: Mapping[str, Aggregate] = field(default_factory=dict)
    sort: tuple[tuple[str, Literal["asc", "desc"]], ...] = ()
    filter: tuple[tuple[str, PanelFilterOp, str | int | float | bool | None], ...] = ()
    time_bucket: TimeBucket | None = None
    width: int = 6
    height: int = 5
    #: Panel ids an earlier page saved for this panel. A saved layout keeps the id it holds; the
    #: console only uses the mapping to find this panel's configuration as that panel's fallback.
    legacy_ids: tuple[str, ...] = ()
    #: Placement among *every* dataset's default panels, lower first; equal values keep declaration
    #: order. Lets an application keep a shipped layout's order when its panels span datasets.
    order: int = 0

    def descriptor(self) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        if self.legacy_ids:
            extra["legacy_ids"] = list(self.legacy_ids)
        if self.order:
            extra["order"] = self.order
        return {
            "id": self.id,
            "title": self.title,
            "plugin": self.plugin,
            "columns": list(self.columns),
            "group_by": list(self.group_by),
            "split_by": list(self.split_by),
            "aggregates": dict(self.aggregates),
            "sort": [list(entry) for entry in self.sort],
            "filter": [list(entry) for entry in self.filter],
            "time_bucket": (
                None
                if self.time_bucket is None
                else {"column": self.time_bucket.column, "unit": self.time_bucket.unit, "name": self.time_bucket.name}
            ),
            "width": self.width,
            "height": self.height,
            **extra,
        }


@dataclass(frozen=True)
class Filter:
    column: str
    op: FilterOp
    value: Any


@dataclass(frozen=True)
class DatasetQuery:
    """A validated read: the row limit, and filters already checked against the declaration."""

    dataset: str
    limit: int
    filters: tuple[Filter, ...] = ()

    def matches(self, row: Mapping[str, Any]) -> bool:
        """Whether ``row`` passes every filter — for providers that filter in memory.

        A missing or ``None`` value never matches, so a range filter cannot admit an unknown.
        Datetimes compare as aware values; a naive one is read as UTC, the library-wide rule.
        """
        for item in self.filters:
            value = row.get(item.column)
            if value is None:
                return False
            if isinstance(value, str) and isinstance(item.value, datetime):
                value = _parse_datetime(value)
                if value is None:
                    return False
            elif isinstance(value, datetime):
                value = _aware(value)
            if item.op == "eq" and value != item.value:
                return False
            if item.op == "in" and value not in item.value:
                return False
            if item.op == "gte" and not value >= item.value:
                return False
            if item.op == "lt" and not value < item.value:
                return False
        return True


@dataclass
class DatasetContext:
    """What a provider may consult besides the query. Never the HTTP request itself."""

    dataset: str
    #: The project's embedded database — for providers over data the project already stores.
    db: Any
    #: The console subject the launcher relayed for, when it sent one — for stricter access rules.
    operator: str | None
    #: Monotonic time by which the provider should stop and report ``complete=False``.
    deadline: float
    _cancelled: Callable[[], bool] = field(default=lambda: False, repr=False)
    _state_of: Callable[[str], Any] = field(default=lambda _extension: None, repr=False)

    def state_of(self, extension_id: str) -> Any:
        """The running state an enabled extension's lifespan yielded (ADR 0256), or ``None``.

        How a provided dataset reads its own extension's configuration — whether conversation
        ratings are offered, how many online offers were dropped — without a module global two
        apps in one process would share (ADR 0287). ``None`` outside a server, or while the
        extension is not running.
        """
        return self._state_of(extension_id)

    def cancelled(self) -> bool:
        """True once the caller has gone or the deadline has passed. Poll it between chunks."""
        return self._cancelled() or time.monotonic() >= self.deadline

    def stop_reason(self) -> str | None:
        if self._cancelled():
            return "cancelled"
        return "deadline" if time.monotonic() >= self.deadline else None


@dataclass(frozen=True)
class DatasetResult:
    """A provider's answer.

    ``truncated``: more rows matched than were returned. ``complete``: the provider saw the whole
    population (a stopped scan is ``False``, and its metrics describe only what it saw).
    ``total_rows``: how many rows matched, when the provider knows.
    """

    rows: Sequence[Mapping[str, Any]]
    truncated: bool = False
    complete: bool = True
    total_rows: int | None = None
    stop_reason: str | None = None
    metrics: Mapping[str, float | int | None] = field(default_factory=dict)


Provider = Callable[[DatasetQuery, DatasetContext], "DatasetResult | Awaitable[DatasetResult]"]


@dataclass(frozen=True)
class Dataset:
    """An application dataset: its descriptor, its limits and its in-process provider."""

    id: str
    title: str
    columns: Sequence[Column]
    provider: Provider
    version: int = 1
    description: str = ""
    metrics: Sequence[Metric] = ()
    panels: Sequence[DefaultPanel] = ()
    default_limit: int = 10_000
    max_limit: int = ROW_CEILING
    deadline_seconds: float = 10.0
    legacy_tables: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "metrics", tuple(self.metrics))
        object.__setattr__(self, "panels", tuple(self.panels))
        _validate(self)

    @property
    def is_async(self) -> bool:
        call = getattr(self.provider, "__call__", None)  # noqa: B004 — a callable object's own method
        return inspect.iscoroutinefunction(self.provider) or inspect.iscoroutinefunction(call)

    def column(self, name: str) -> Column | None:
        return next((column for column in self.columns if column.name == name), None)

    def descriptor(self) -> dict[str, Any]:
        """The serializable, versioned description the console renders. Never the provider."""
        return {
            "id": self.id,
            "version": self.version,
            "title": self.title,
            "description": self.description,
            "columns": [column.descriptor() for column in self.columns],
            **({"legacy_tables": list(self.legacy_tables)} if self.legacy_tables else {}),
            "metrics": [metric.descriptor() for metric in self.metrics],
            "panels": [panel.descriptor() for panel in self.panels],
            "limits": {
                "default_rows": self.default_limit,
                "max_rows": self.max_limit,
                "deadline_seconds": self.deadline_seconds,
                "max_filters": MAX_FILTERS,
            },
        }

    def query(self, limit: int | None, filters: Sequence[Mapping[str, Any]]) -> DatasetQuery:
        """Validate a read against this declaration. Raises :class:`DatasetQueryError`."""
        if limit is None:
            limit = self.default_limit
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= self.max_limit:
            raise DatasetQueryError(f"limit must be an integer between 1 and {self.max_limit}")
        if len(filters) > MAX_FILTERS:
            raise DatasetQueryError(f"at most {MAX_FILTERS} filters")
        checked = []
        for raw in filters:
            name, op, value = raw.get("column"), raw.get("op"), raw.get("value")
            column = self.column(name) if isinstance(name, str) else None
            if column is None:
                raise DatasetQueryError(f"unknown filter column {name!r}")
            if op not in column.filters:
                raise DatasetQueryError(f"column {column.name!r} does not accept filter {op!r}")
            if op == "in":
                if not isinstance(value, list) or not 1 <= len(value) <= MAX_FILTER_VALUES:
                    raise DatasetQueryError(f"filter 'in' on {column.name!r} needs 1-{MAX_FILTER_VALUES} values")
                coerced: Any = tuple(_filter_value(column, item) for item in value)
            else:
                coerced = _filter_value(column, value)
            checked.append(Filter(column.name, op, coerced))
        return DatasetQuery(dataset=self.id, limit=limit, filters=tuple(checked))


def _filter_value(column: Column, value: Any) -> Any:
    converted = _value(column.type, value)
    if converted is _INVALID or converted is None:
        raise DatasetQueryError(f"filter value for {column.name!r} must be a {column.type}")
    return _parse_datetime(converted) if column.type == "datetime" else converted


def _validate(dataset: Dataset) -> None:
    if not isinstance(dataset.id, str) or not DATASET_ID.fullmatch(dataset.id):
        raise _fail(str(dataset.id), "id must be namespaced lowercase, like 'shop.orders'")
    ident = dataset.id
    if len(dataset.legacy_tables) > 16 or any(
        not isinstance(key, str)
        or not NAME.fullmatch(key)
        or key in {"conversations", "turns", "annotations", "subagents", "subagent_runs", "spend"}
        for key in dataset.legacy_tables
    ):
        raise _fail(ident, "legacy_tables must contain at most 16 simple table keys")
    object.__setattr__(dataset, "legacy_tables", tuple(dataset.legacy_tables))
    if isinstance(dataset.version, bool) or not isinstance(dataset.version, int) or dataset.version < 1:
        raise _fail(ident, "version must be a positive integer")
    _text(ident, "title", dataset.title, MAX_TITLE)
    _text(ident, "description", dataset.description, MAX_DESCRIPTION, required=False)
    if not callable(dataset.provider):
        raise _fail(ident, "provider must be callable")
    if not 1 <= len(dataset.columns) <= MAX_COLUMNS:
        raise _fail(ident, f"declare between 1 and {MAX_COLUMNS} columns")
    names: set[str] = set()
    for column in dataset.columns:
        if not isinstance(column, Column) or not isinstance(column.name, str) or not NAME.fullmatch(column.name):
            raise _fail(ident, f"invalid column {getattr(column, 'name', column)!r}")
        if column.name in names:
            raise _fail(ident, f"duplicate column {column.name!r}")
        names.add(column.name)
        if column.type not in get_args(ColumnType):
            raise _fail(ident, f"column {column.name!r} has unknown type {column.type!r}")
        if column.role is not None and column.role not in get_args(ColumnRole):
            raise _fail(ident, f"column {column.name!r} has unknown role {column.role!r}")
        if column.title is not None:
            _text(ident, f"column {column.name!r} title", column.title, MAX_TITLE)
        _text(ident, f"column {column.name!r} description", column.description, MAX_DESCRIPTION, required=False)
        object.__setattr__(column, "filters", tuple(column.filters))
        for op in column.filters:
            if op not in get_args(FilterOp):
                raise _fail(ident, f"column {column.name!r} declares unknown filter {op!r}")
            if op in {"gte", "lt"} and column.type not in _ORDERED_TYPES:
                raise _fail(ident, f"column {column.name!r} is a {column.type}; range filters need an ordered type")
        if column.role == "time" and column.type != "datetime":
            raise _fail(ident, f"column {column.name!r} has role 'time' but is not a datetime")
        if column.role in {"conversation_tenant", "conversation_id"} and column.type != "string":
            raise _fail(ident, f"column {column.name!r} links a conversation and must be a string")
    roles = [column.role for column in dataset.columns]
    for role in ("conversation_tenant", "conversation_id"):
        if roles.count(role) > 1:
            raise _fail(ident, f"at most one column may have role {role!r}")
    if ("conversation_tenant" in roles) != ("conversation_id" in roles):
        raise _fail(ident, "a conversation link needs both a 'conversation_tenant' and a 'conversation_id' column")

    if not 1 <= dataset.default_limit <= dataset.max_limit <= ROW_CEILING:
        raise _fail(ident, f"limits must satisfy 1 <= default_limit <= max_limit <= {ROW_CEILING}")
    if not isinstance(dataset.deadline_seconds, int | float) or not 0 < dataset.deadline_seconds <= DEADLINE_CEILING:
        raise _fail(ident, f"deadline_seconds must be within (0, {DEADLINE_CEILING}]")

    if len(dataset.metrics) > MAX_METRICS:
        raise _fail(ident, f"at most {MAX_METRICS} metrics")
    metric_ids: set[str] = set()
    for metric in dataset.metrics:
        if not isinstance(metric, Metric) or not isinstance(metric.id, str) or not NAME.fullmatch(metric.id):
            raise _fail(ident, f"invalid metric {getattr(metric, 'id', metric)!r}")
        if metric.id in metric_ids:
            raise _fail(ident, f"duplicate metric {metric.id!r}")
        metric_ids.add(metric.id)
        _text(ident, f"metric {metric.id!r} title", metric.title, MAX_TITLE)
        if metric.format not in get_args(MetricFormat):
            raise _fail(ident, f"metric {metric.id!r} has unknown format {metric.format!r}")

    if len(dataset.panels) > MAX_PANELS:
        raise _fail(ident, f"at most {MAX_PANELS} default panels")
    panel_ids: set[str] = set()
    for panel in dataset.panels:
        _validate_panel(ident, dataset, panel, panel_ids)


def _validate_panel(ident: str, dataset: Dataset, panel: DefaultPanel, seen: set[str]) -> None:
    if not isinstance(panel, DefaultPanel) or not isinstance(panel.id, str) or not PANEL_ID.fullmatch(panel.id):
        raise _fail(ident, f"invalid panel id {getattr(panel, 'id', panel)!r}")
    if panel.id in seen:
        raise _fail(ident, f"duplicate panel {panel.id!r}")
    seen.add(panel.id)
    where = f"panel {panel.id!r}"
    _text(ident, f"{where} title", panel.title, MAX_TITLE)
    if panel.plugin not in get_args(Plugin):
        raise _fail(ident, f"{where} uses unsupported plugin {panel.plugin!r}")
    if isinstance(panel.width, bool) or not isinstance(panel.width, int) or not 1 <= panel.width <= 12:
        raise _fail(ident, f"{where} width must be 1-12")
    if isinstance(panel.height, bool) or not isinstance(panel.height, int) or not 3 <= panel.height <= 24:
        raise _fail(ident, f"{where} height must be 3-24")
    if isinstance(panel.order, bool) or not isinstance(panel.order, int) or not -1000 <= panel.order <= 1000:
        raise _fail(ident, f"{where} order must be an integer within -1000..1000")
    object.__setattr__(panel, "legacy_ids", tuple(panel.legacy_ids))
    if len(panel.legacy_ids) > MAX_LEGACY_IDS or any(
        not isinstance(legacy, str) or not LEGACY_PANEL_ID.fullmatch(legacy) for legacy in panel.legacy_ids
    ):
        raise _fail(ident, f"{where} legacy_ids must be at most {MAX_LEGACY_IDS} saved panel ids")
    for name in ("columns", "group_by", "split_by", "sort", "filter"):
        object.__setattr__(panel, name, tuple(tuple(v) if isinstance(v, list) else v for v in getattr(panel, name)))
    object.__setattr__(panel, "aggregates", dict(panel.aggregates))

    available = {column.name for column in dataset.columns}
    bucket = panel.time_bucket
    if bucket is not None:
        column = dataset.column(bucket.column)
        if column is None or column.type != "datetime":
            raise _fail(ident, f"{where} buckets {bucket.column!r}, which is not a datetime column")
        if bucket.unit not in get_args(BucketUnit):
            raise _fail(ident, f"{where} uses unknown bucket unit {bucket.unit!r}")
        if not NAME.fullmatch(bucket.name) or bucket.name in available:
            raise _fail(ident, f"{where} bucket name {bucket.name!r} must be a new column name")
        available = available | {bucket.name}

    def known(name: object, what: str) -> None:
        if name not in available:
            raise _fail(ident, f"{where} {what} names unknown column {name!r}")

    for name in panel.columns:
        known(name, "columns")
    for name in panel.group_by:
        known(name, "group_by")
    for name in panel.split_by:
        known(name, "split_by")
    for name, aggregate in panel.aggregates.items():
        known(name, "aggregates")
        if aggregate not in get_args(Aggregate):
            raise _fail(ident, f"{where} uses unknown aggregate {aggregate!r}")
    for entry in panel.sort:
        if len(entry) != 2 or entry[1] not in {"asc", "desc"}:
            raise _fail(ident, f"{where} sort entries are (column, 'asc'|'desc')")
        known(entry[0], "sort")
    for entry in panel.filter:
        if len(entry) != 3 or entry[1] not in get_args(PanelFilterOp):
            raise _fail(ident, f"{where} filter entries are (column, operator, value)")
        known(entry[0], "filter")
        if entry[2] is not None and not isinstance(entry[2], str | int | float | bool):
            raise _fail(ident, f"{where} filter values must be scalars")


def validate_datasets(datasets: Sequence[Dataset]) -> tuple[Dataset, ...]:
    """The whole set an application configured: typed, unique, bounded."""
    checked = tuple(datasets)
    if len(checked) > MAX_DATASETS:
        raise DatasetDefinitionError(f"at most {MAX_DATASETS} analytics datasets")
    seen: set[str] = set()
    legacy: set[str] = set()
    legacy_panels: set[str] = set()
    for dataset in checked:
        if not isinstance(dataset, Dataset):
            raise DatasetDefinitionError(f"analytics datasets must be Dataset instances, got {type(dataset).__name__}")
        if dataset.id in seen:
            raise DatasetDefinitionError(f"duplicate analytics dataset {dataset.id!r}")
        seen.add(dataset.id)
        for key in dataset.legacy_tables:
            if key in legacy:
                raise DatasetDefinitionError(f"duplicate analytics legacy table {key!r}")
            legacy.add(key)
        for panel in dataset.panels:
            for legacy_id in panel.legacy_ids:
                # One saved id resolves to one panel. A current id (`dataset/panel`) cannot be declared:
                # the slash is outside LEGACY_PANEL_ID.
                if legacy_id in legacy_panels:
                    raise DatasetDefinitionError(f"analytics legacy panel id {legacy_id!r} is ambiguous")
                legacy_panels.add(legacy_id)
    return checked


def discovery_payload(datasets: Sequence[Dataset], *, imports: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "datasets": [d.descriptor() for d in datasets]}
    if imports:
        payload["imports"] = True
    return payload


# --- layout import -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ImportedPanel:
    """A panel an application's earlier dashboard saved, mapped by the application onto a dataset.

    The application reads its own store and names the dataset each panel now reads; nothing about
    the earlier store's table names crosses to the console. ``config`` is the pivot viewer's saved
    configuration, carried as data.
    """

    dataset: str
    title: str
    config: Mapping[str, Any]


#: Called with the console operator the launcher authenticated (``None`` when it sent none) and
#: returns that operator's saved panels. Reading, never writing: an import leaves the earlier store
#: untouched, so it stays the backup and a rollback still finds it.
LayoutImport = Callable[[str | None], "Sequence[ImportedPanel] | Awaitable[Sequence[ImportedPanel]]"]


def normalize_imports(datasets: Sequence[Dataset], panels: object) -> dict[str, Any]:
    """Check an importer's answer against the configured datasets and bound it."""
    if not isinstance(panels, Sequence) or isinstance(panels, str | bytes):
        raise ProviderContractError("a layout import returns a sequence of ImportedPanel")
    if len(panels) > MAX_IMPORTED_PANELS:
        raise ProviderContractError(f"a layout import returns at most {MAX_IMPORTED_PANELS} panels")
    known = {dataset.id for dataset in datasets}
    shaped = []
    for index, panel in enumerate(panels):
        if not isinstance(panel, ImportedPanel):
            raise ProviderContractError(f"imported panel {index} is not an ImportedPanel")
        if panel.dataset not in known:
            raise ProviderContractError(f"imported panel {index} names unknown dataset {panel.dataset!r}")
        if not isinstance(panel.title, str) or not panel.title.strip() or len(panel.title) > MAX_TITLE:
            raise ProviderContractError(f"imported panel {index} title must be 1-{MAX_TITLE} characters")
        if not isinstance(panel.config, Mapping):
            raise ProviderContractError(f"imported panel {index} config is not an object")
        try:
            encoded = json.dumps(dict(panel.config), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ProviderContractError(f"imported panel {index} config is not JSON") from exc
        if len(encoded.encode()) > MAX_IMPORTED_CONFIG_BYTES:
            raise ProviderContractError(f"imported panel {index} config is too large")
        shaped.append({"dataset": panel.dataset, "title": panel.title, "config": json.loads(encoded)})
    return {"panels": shaped}


# --- provider answers --------------------------------------------------------------------------

_INVALID = object()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _aware(value)
    if isinstance(value, str):
        try:
            return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _value(kind: str, value: Any) -> Any:
    """One cell, converted to its wire form, or ``_INVALID``. ``None`` is always allowed."""
    if value is None:
        return None
    if kind == "string":
        return value if isinstance(value, str) and len(value) <= MAX_STRING_VALUE else _INVALID
    if kind == "integer":
        return value if isinstance(value, int) and not isinstance(value, bool) else _INVALID
    if kind == "float":
        if isinstance(value, bool) or not isinstance(value, int | float):
            return _INVALID
        return float(value) if math.isfinite(value) else _INVALID
    if kind == "boolean":
        return value if isinstance(value, bool) else _INVALID
    if kind == "datetime":
        if isinstance(value, date) and not isinstance(value, datetime):
            value = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
        parsed = _parse_datetime(value)
        return _INVALID if parsed is None else parsed.isoformat()
    return _INVALID


def normalize_result(dataset: Dataset, query: DatasetQuery, result: object) -> dict[str, Any]:
    """Check a provider's answer against the declaration and shape the response body.

    The limit is enforced here whatever the provider did: a provider that returns more rows than
    asked is cut to the limit and the answer says ``truncated`` — the table the operator sees is
    never silently larger or silently partial.
    """
    if not isinstance(result, DatasetResult):
        raise ProviderContractError(f"provider returned {type(result).__name__}, not DatasetResult")
    if not isinstance(result.rows, Sequence) or isinstance(result.rows, str | bytes):
        raise ProviderContractError("rows must be a sequence of mappings")
    if not isinstance(result.complete, bool) or not isinstance(result.truncated, bool):
        raise ProviderContractError("complete and truncated must be booleans")
    kinds = {column.name: column.type for column in dataset.columns}
    truncated = bool(result.truncated) or len(result.rows) > query.limit
    rows: list[dict[str, Any]] = []
    for index, row in enumerate(result.rows[: query.limit]):
        if not isinstance(row, Mapping):
            raise ProviderContractError(f"row {index} is not a mapping")
        unknown = [key for key in row if key not in kinds]
        if unknown:
            raise ProviderContractError(f"row {index} has undeclared column {unknown[0]!r}")
        shaped: dict[str, Any] = {}
        for name, kind in kinds.items():
            value = _value(kind, row.get(name))
            if value is _INVALID:
                raise ProviderContractError(f"row {index} column {name!r} is not a {kind}")
            shaped[name] = value
        rows.append(shaped)
    declared = {metric.id for metric in dataset.metrics}
    metrics: dict[str, float | int | None] = {}
    for key, value in dict(result.metrics).items():
        if key not in declared:
            raise ProviderContractError(f"undeclared metric {key!r}")
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value)
        ):
            raise ProviderContractError(f"metric {key!r} is not a finite number")
        metrics[key] = value
    total = result.total_rows
    if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < len(rows)):
        raise ProviderContractError("total_rows must be an integer no smaller than the rows returned")
    if result.stop_reason is not None and (not isinstance(result.stop_reason, str) or len(result.stop_reason) > 200):
        raise ProviderContractError("stop_reason must be a short string")
    return {
        "dataset": {"id": dataset.id, "version": dataset.version},
        "rows": rows,
        "metrics": metrics,
        "stats": {
            "returned_rows": len(rows),
            "limit": query.limit,
            "truncated": truncated,
            "complete": bool(result.complete),
            "total_rows": total,
            "stop_reason": result.stop_reason,
        },
    }
