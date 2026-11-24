/**
 * Application datasets: descriptors a project declares, read and rendered with no code of their own.
 *
 * A project configured with `analytics(datasets=[...])` (`ragbits_analytics.datasets`) announces only
 * that it has datasets; the definitions — column types, roles, metrics, default panels — are read
 * through the launcher's authenticated route, and each dataset's rows through a second one. Nothing
 * here knows what an order or a ticket is: this module turns a validated descriptor into a table, a
 * set of Perspective panels and a status clause, so one console build serves every application.
 *
 * Descriptors are untrusted input, validated as strictly as the library validates them. A document
 * in an unknown schema version is refused whole, naming the version; one malformed dataset is
 * skipped with its reason in the status line while the others load. A provider failure is a warning
 * naming the dataset — never an empty table, which would read as "no data".
 */
import { readinessOf, type LinkFilter, type ModuleReadiness } from '../insights/contract'
import { datasetImportsPath, datasetQueryPath, datasetsPath } from '../launcherAnalytics'
import { describeScopeNote, scopeRows, sinceDate, UNSCOPED, type PageScope, type ScopeColumns, type ScopeNote } from './scope'
import {
    messageOf,
    type AnalyticsSource,
    type ColumnType,
    type LoadedTable,
    type PanelSpec,
    type ShippedPreset,
    type SourceLoad,
    type SourceOutcome,
} from './sources'

export const DATASET_SCHEMA_VERSION = 1

/** Mirrors `ragbits_analytics.datasets.DATASET_ID`. The dot is what keeps a key off every legacy name. */
export const DATASET_ID = /^[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,2}$/
const NAME = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/
const PANEL_ID = /^[a-z0-9][a-z0-9_-]{0,63}$/
/** Mirrors `ragbits_analytics.datasets.LEGACY_PANEL_ID`: a panel id an older page saved. */
const LEGACY_PANEL_ID = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$/
const MAX_LEGACY_IDS = 8
const MAX_IMPORTED_PANELS = 50
const MAX_DATASETS = 32

const COLUMN_TYPES: readonly ColumnType[] = ['string', 'integer', 'float', 'boolean', 'datetime']
const ROLES = ['time', 'value', 'category', 'identifier', 'conversation_tenant', 'conversation_id'] as const
const FILTER_OPS = ['eq', 'in', 'gte', 'lt'] as const
const METRIC_FORMATS = ['number', 'currency_usd', 'percent', 'duration_ms'] as const
const PLUGINS = ['Datagrid', 'Y Bar', 'X Bar', 'Y Line', 'Y Area', 'Y Scatter', 'X/Y Scatter', 'Treemap', 'Sunburst'] as const
const AGGREGATES = ['sum', 'count', 'avg', 'min', 'max', 'last', 'distinct count'] as const
const BUCKET_UNITS = ['m', 'h', 'D', 'W', 'M', 'Y'] as const
const PANEL_FILTER_OPS = ['==', '!=', '>', '>=', '<', '<=', 'contains', 'is null', 'is not null'] as const

export type ColumnRole = (typeof ROLES)[number]
export type MetricFormat = (typeof METRIC_FORMATS)[number]

export interface DatasetColumn {
    name: string
    type: ColumnType
    title: string
    description: string
    role: ColumnRole | null
    filters: string[]
}

export interface DatasetMetric {
    id: string
    title: string
    format: MetricFormat
}

export interface DatasetPanel {
    id: string
    title: string
    plugin: (typeof PLUGINS)[number]
    columns: string[]
    group_by: string[]
    split_by: string[]
    aggregates: Record<string, string>
    sort: [string, 'asc' | 'desc'][]
    filter: [string, string, unknown][]
    time_bucket: { column: string; unit: string; name: string } | null
    width: number
    height: number
    /** Saved panel ids this default answers for, declared by the application. */
    legacy_ids: string[]
    /** Placement among every dataset's default panels, lower first; ties keep declaration order. */
    order: number
}

export interface DatasetDescriptor {
    legacy_tables?: string[]
    id: string
    version: number
    title: string
    description: string
    columns: DatasetColumn[]
    metrics: DatasetMetric[]
    panels: DatasetPanel[]
    limits: { default_rows: number; max_rows: number }
}

export interface Discovery {
    datasets: DatasetDescriptor[]
    /** The application offers panels its earlier dashboard saved, mapped onto these datasets. */
    imports: boolean
    /** Datasets refused, each with its reason — surfaced, not silently dropped. */
    rejected: { id: string; reason: string }[]
    /** The Analytics module's `insights` readiness block; `null` from a project older than it. */
    readiness: ModuleReadiness | null
    /** The application's shipped Insights layout, when it configured a readable one. */
    preset?: ShippedPreset
    /** Why a configured layout could not be read, when it could not. */
    presetError?: string
}

export interface DatasetAnswer {
    rows: Record<string, unknown>[]
    metrics: Record<string, number | null>
    stats: { returned_rows: number; limit: number; truncated: boolean; complete: boolean; total_rows: number | null; stop_reason: string | null }
}

class Incompatible extends Error {}

function isRecord(value: unknown): value is Record<string, unknown> {
    return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function fail(reason: string): never {
    throw new Incompatible(reason)
}

function text(value: unknown, what: string, max = 2000): string {
    if (typeof value !== 'string' || value.length > max) fail(`${what} is not a string`)
    return value
}

function positiveInt(value: unknown, what: string): number {
    if (!Number.isInteger(value) || (value as number) < 1) fail(`${what} is not a positive integer`)
    return value as number
}

function oneOf<T extends string>(value: unknown, allowed: readonly T[], what: string): T {
    if (!allowed.includes(value as T)) fail(`${what} ${JSON.stringify(value)} is not supported`)
    return value as T
}

function names(value: unknown, known: Set<string>, what: string): string[] {
    if (!Array.isArray(value)) fail(`${what} is not a list`)
    for (const name of value) if (typeof name !== 'string' || !known.has(name)) fail(`${what} names unknown column ${JSON.stringify(name)}`)
    return value as string[]
}

function parseColumn(value: unknown): DatasetColumn {
    if (!isRecord(value) || typeof value.name !== 'string' || !NAME.test(value.name)) fail('a column has an invalid name')
    const name = value.name
    const filters = Array.isArray(value.filters) ? value.filters : fail(`column ${name} filters are not a list`)
    return {
        name,
        type: oneOf(value.type, COLUMN_TYPES, `column ${name} type`),
        title: value.title === undefined ? name : text(value.title, `column ${name} title`, 160),
        description: value.description === undefined ? '' : text(value.description, `column ${name} description`),
        role: value.role === null || value.role === undefined ? null : oneOf(value.role, ROLES, `column ${name} role`),
        filters: filters.map((op) => oneOf(op, FILTER_OPS, `column ${name} filter`)),
    }
}

function parsePanel(value: unknown, columns: Set<string>, datetimes: Set<string>): DatasetPanel {
    if (!isRecord(value) || typeof value.id !== 'string' || !PANEL_ID.test(value.id)) fail('a panel has an invalid id')
    const where = `panel ${value.id}`
    let bucket: DatasetPanel['time_bucket'] = null
    const available = new Set(columns)
    if (value.time_bucket !== null && value.time_bucket !== undefined) {
        const raw = value.time_bucket
        if (!isRecord(raw) || typeof raw.column !== 'string' || !datetimes.has(raw.column)) fail(`${where} buckets a column that is not a datetime`)
        if (typeof raw.name !== 'string' || !NAME.test(raw.name) || columns.has(raw.name)) fail(`${where} bucket name is invalid`)
        bucket = { column: raw.column, unit: oneOf(raw.unit, BUCKET_UNITS, `${where} bucket unit`), name: raw.name }
        available.add(raw.name)
    }
    const aggregates = isRecord(value.aggregates) ? value.aggregates : fail(`${where} aggregates are not an object`)
    for (const [column, aggregate] of Object.entries(aggregates)) {
        if (!available.has(column)) fail(`${where} aggregates unknown column ${JSON.stringify(column)}`)
        oneOf(aggregate, AGGREGATES, `${where} aggregate`)
    }
    const sort = Array.isArray(value.sort) ? value.sort : fail(`${where} sort is not a list`)
    for (const entry of sort) {
        if (!Array.isArray(entry) || entry.length !== 2 || !available.has(entry[0]) || (entry[1] !== 'asc' && entry[1] !== 'desc')) fail(`${where} has an invalid sort`)
    }
    const filter = Array.isArray(value.filter) ? value.filter : fail(`${where} filter is not a list`)
    for (const entry of filter) {
        if (!Array.isArray(entry) || entry.length !== 3 || !available.has(entry[0])) fail(`${where} has an invalid filter`)
        oneOf(entry[1], PANEL_FILTER_OPS, `${where} filter operator`)
        if (entry[2] !== null && !['string', 'number', 'boolean'].includes(typeof entry[2])) fail(`${where} filter value is not a scalar`)
    }
    const width = positiveInt(value.width, `${where} width`)
    const height = positiveInt(value.height, `${where} height`)
    if (width > 12 || height > 24) fail(`${where} is larger than the grid`)
    const legacyIds = value.legacy_ids ?? []
    if (!Array.isArray(legacyIds) || legacyIds.length > MAX_LEGACY_IDS || legacyIds.some((id) => typeof id !== 'string' || !LEGACY_PANEL_ID.test(id))) {
        fail(`${where} legacy_ids is invalid`)
    }
    const order = value.order ?? 0
    if (!Number.isInteger(order) || Math.abs(order as number) > 1000) fail(`${where} order is invalid`)
    return {
        id: value.id,
        title: text(value.title, `${where} title`, 160),
        plugin: oneOf(value.plugin, PLUGINS, `${where} plugin`),
        columns: names(value.columns, available, `${where} columns`),
        group_by: names(value.group_by, available, `${where} group_by`),
        split_by: names(value.split_by, available, `${where} split_by`),
        aggregates: aggregates as Record<string, string>,
        sort: sort as DatasetPanel['sort'],
        filter: filter as DatasetPanel['filter'],
        time_bucket: bucket,
        width,
        height,
        legacy_ids: legacyIds as string[],
        order: order as number,
    }
}

/** One descriptor, or an {@link Incompatible} naming what is wrong with it. */
export function parseDescriptor(value: unknown): DatasetDescriptor {
    if (!isRecord(value)) fail('a dataset is not an object')
    if (typeof value.id !== 'string' || !DATASET_ID.test(value.id)) fail(`dataset id ${JSON.stringify(value.id)} is not namespaced`)
    const rawColumns = Array.isArray(value.columns) && value.columns.length > 0 ? value.columns : fail('it declares no columns')
    const columns = rawColumns.map(parseColumn)
    const columnNames = new Set(columns.map((column) => column.name))
    if (columnNames.size !== columns.length) fail('it declares a column twice')
    const datetimes = new Set(columns.filter((column) => column.type === 'datetime').map((column) => column.name))
    const tenant = columns.filter((column) => column.role === 'conversation_tenant')
    const conversation = columns.filter((column) => column.role === 'conversation_id')
    if (tenant.length > 1 || conversation.length > 1 || tenant.length !== conversation.length) fail('its conversation link is incomplete')
    const metrics = (Array.isArray(value.metrics) ? value.metrics : fail('metrics are not a list')).map((metric): DatasetMetric => {
        if (!isRecord(metric) || typeof metric.id !== 'string' || !NAME.test(metric.id)) fail('a metric has an invalid id')
        return { id: metric.id, title: text(metric.title, `metric ${metric.id} title`, 160), format: oneOf(metric.format, METRIC_FORMATS, `metric ${metric.id} format`) }
    })
    const panels = (Array.isArray(value.panels) ? value.panels : fail('panels are not a list')).map((panel) => parsePanel(panel, columnNames, datetimes))
    if (new Set(panels.map((panel) => panel.id)).size !== panels.length) fail('it declares a panel twice')
    const limits = isRecord(value.limits) ? value.limits : fail('it declares no limits')
    const legacy = value.legacy_tables ?? []
    if (!Array.isArray(legacy) || legacy.length > 16 || legacy.some((key) => typeof key !== 'string' || !NAME.test(key))) fail('legacy_tables is invalid')
    const defaultRows = positiveInt(limits.default_rows, 'default_rows')
    const maxRows = positiveInt(limits.max_rows, 'max_rows')
    if (defaultRows > maxRows) fail('default_rows exceeds max_rows')
    return {
        id: value.id,
        legacy_tables: legacy,
        version: positiveInt(value.version, 'version'),
        title: text(value.title, 'title', 160),
        description: value.description === undefined ? '' : text(value.description, 'description'),
        columns,
        metrics,
        panels,
        limits: { default_rows: defaultRows, max_rows: maxRows },
    }
}

/**
 * The discovery document. Throws on a document this console cannot read at all; collects a dataset
 * it cannot read into `rejected` so the rest still load.
 */
export function parseDiscovery(value: unknown): Discovery {
    if (!isRecord(value)) throw new Error('the dataset discovery answer is not an object')
    if (value.schema_version !== DATASET_SCHEMA_VERSION) {
        throw new Error(
            `datasets use schema version ${JSON.stringify(value.schema_version)}; this console reads version ${DATASET_SCHEMA_VERSION} — update the launcher`
        )
    }
    if (!Array.isArray(value.datasets) || value.datasets.length > MAX_DATASETS) throw new Error('the dataset discovery answer has no dataset list')
    if (value.imports !== undefined && typeof value.imports !== 'boolean') throw new Error('the dataset discovery answer has an invalid imports flag')
    const discovery: Discovery = { datasets: [], imports: value.imports === true, rejected: [], readiness: readinessOf(value) }
    if (value.layout !== undefined) {
        try {
            discovery.preset = parsePreset(value.layout)
        } catch (cause) {
            if (!(cause instanceof Incompatible)) throw cause
            discovery.presetError = cause.message
        }
    }
    const seen = new Set<string>()
    for (const raw of value.datasets) {
        const id = isRecord(raw) && typeof raw.id === 'string' ? raw.id : '(unnamed)'
        try {
            const dataset = parseDescriptor(raw)
            if (seen.has(dataset.id)) fail('its id is declared twice')
            seen.add(dataset.id)
            discovery.datasets.push(dataset)
        } catch (cause) {
            if (!(cause instanceof Incompatible)) throw cause
            discovery.rejected.push({ id, reason: cause.message })
        }
    }
    return discovery
}

/** A shipped-layout panel reference: a native panel id, or `dataset/panel`. */
const PANEL_REF = /^(?:[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,2}\/)?[a-z0-9][a-z0-9_-]{0,63}$/

/** The `layout` of a discovery answer — the application's shipped Insights layout. */
export function parsePreset(value: unknown): ShippedPreset {
    if (!isRecord(value)) fail('the shipped layout is not an object')
    const panels = Array.isArray(value.panels) ? value.panels : fail('the shipped layout names no panel list')
    if (panels.length > 50 || panels.some((id) => typeof id !== 'string' || !PANEL_REF.test(id))) fail('the shipped layout names an invalid panel')
    if (typeof value.rest !== 'boolean') fail('the shipped layout has no rest flag')
    return { title: text(value.title, 'the shipped layout title', 160), panels: panels as string[], rest: value.rest }
}

/** A dataset read's answer, checked for the shape the dashboard relies on. */
export function parseAnswer(value: unknown, dataset: DatasetDescriptor): DatasetAnswer {
    if (!isRecord(value) || !Array.isArray(value.rows) || !isRecord(value.stats) || !isRecord(value.metrics)) {
        throw new Error('the dataset answer is incompatible — restart the project and reload this page')
    }
    const stats = value.stats
    if (typeof stats.truncated !== 'boolean' || typeof stats.complete !== 'boolean' || !Number.isInteger(stats.returned_rows)) {
        throw new Error('the dataset answer carries no completeness')
    }
    const declared = new Set(dataset.columns.map((column) => column.name))
    for (const row of value.rows) {
        if (!isRecord(row) || Object.keys(row).some((key) => !declared.has(key))) throw new Error('the dataset answer has an undeclared column')
    }
    return value as unknown as DatasetAnswer
}

/** The table a dataset loads into. Its key is the dataset id — what a saved panel stores. */
export function datasetTable(dataset: DatasetDescriptor, answer: DatasetAnswer): LoadedTable {
    const tenant = dataset.columns.find((column) => column.role === 'conversation_tenant')
    const conversation = dataset.columns.find((column) => column.role === 'conversation_id')
    return {
        key: dataset.id,
        legacyTables: dataset.legacy_tables,
        title: dataset.title,
        schema: Object.fromEntries(dataset.columns.map((column) => [column.name, column.type])),
        rows: answer.rows,
        preferredColumns: dataset.columns.filter((column) => column.role === 'category' || column.role === 'time').map((column) => column.name),
        conversationLink: tenant && conversation ? { tenantColumn: tenant.name, idColumn: conversation.name } : undefined,
        serverFilters: Object.fromEntries(dataset.columns.filter((column) => column.filters.length).map((column) => [column.name, column.filters])),
    }
}

/** A filter as the dataset query operation takes it. */
export interface QueryFilter {
    column: string
    op: string
    value: unknown
}

/** The page scope against one dataset: what its provider filters, and what is left to say. */
export interface DatasetScope {
    filters: QueryFilter[]
    note: ScopeNote
    columns: ScopeColumns
}

/**
 * How the page scope reaches a dataset. The agent is the column named `agent`; the time window is
 * the dataset's `time`-role column. Server-side when the column accepts the operator, in the
 * browser when the column exists without one, unsupported when there is no such column.
 */
export function scopeDataset(dataset: DatasetDescriptor, scope: PageScope, now: Date = new Date()): DatasetScope {
    const agent = dataset.columns.find((column) => column.name === 'agent')
    const time = dataset.columns.find((column) => column.role === 'time')
    const filters: QueryFilter[] = []
    const note: ScopeNote = { agent: 'unused', time: 'unused' }
    if (scope.agent !== null) {
        if (agent?.filters.includes('eq')) {
            filters.push({ column: agent.name, op: 'eq', value: scope.agent })
            note.agent = 'server'
        } else note.agent = agent ? 'browser' : 'unsupported'
    }
    const bound = sinceDate(scope.since, now)
    if (bound !== null) {
        if (time?.filters.includes('gte')) {
            filters.push({ column: time.name, op: 'gte', value: bound.toISOString() })
            note.time = 'server'
        } else note.time = time ? 'browser' : 'unsupported'
    }
    return { filters, note, columns: { agentColumn: agent?.name, timeColumn: time?.name } }
}

/** One read of a dataset: its answer, or the failure in words. A failure is never an empty table. */
export async function readDataset(
    project: string,
    dataset: DatasetDescriptor,
    filters: QueryFilter[],
    signal: AbortSignal
): Promise<{ answer: DatasetAnswer } | { error: string }> {
    try {
        const reply = await fetch(datasetQueryPath(project, dataset.id), {
            method: 'POST',
            signal,
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(filters.length ? { limit: dataset.limits.default_rows, filters } : { limit: dataset.limits.default_rows }),
        })
        if (!reply.ok) return { error: await failureOf(reply) }
        return { answer: parseAnswer(await reply.json(), dataset) }
    } catch (cause) {
        if (signal.aborted) throw cause
        return { error: messageOf(cause) }
    }
}

/** A loaded answer as the Insights summary reads it, rows already narrowed by the page scope. */
export function outcomeOf(dataset: DatasetDescriptor, read: { answer: DatasetAnswer } | { error: string }, rows?: Record<string, unknown>[], note?: ScopeNote): SourceOutcome {
    if ('error' in read) return { key: dataset.id, title: dataset.title, state: 'failed', error: read.error, scope: note }
    return {
        key: dataset.id,
        title: dataset.title,
        state: 'loaded',
        rows: rows ?? read.answer.rows,
        metrics: read.answer.metrics,
        stats: read.answer.stats,
        scope: note,
    }
}

/** The panel id a dataset's default panel is saved under: stable across loads and across datasets. */
export function datasetPanelId(dataset: string, panel: string): string {
    return `${dataset}/${panel}`
}

/**
 * A declarative default panel as a Perspective viewer config. The time bucket becomes Perspective's
 * own expression here, from a validated column name and unit — the descriptor never carries
 * expression text.
 */
export function panelSpec(dataset: DatasetDescriptor, panel: DatasetPanel): PanelSpec {
    const config: Record<string, unknown> = {
        plugin: panel.plugin,
        columns: panel.columns.length ? panel.columns : dataset.columns.map((column) => column.name),
    }
    if (panel.group_by.length) config.group_by = panel.group_by
    if (panel.split_by.length) config.split_by = panel.split_by
    if (Object.keys(panel.aggregates).length) config.aggregates = panel.aggregates
    if (panel.sort.length) config.sort = panel.sort
    if (panel.filter.length) {
        config.filter = panel.filter.map(([column, op, value]) => (op === 'is null' || op === 'is not null' ? [column, op] : [column, op, value]))
    }
    if (panel.time_bucket) {
        config.expressions = { [panel.time_bucket.name]: `bucket("${panel.time_bucket.column}", '${panel.time_bucket.unit}')` }
    }
    const spec: PanelSpec = { id: datasetPanelId(dataset.id, panel.id), title: panel.title, table: dataset.id, w: panel.width, h: panel.height, config }
    if (panel.legacy_ids.length) spec.legacyIds = [...panel.legacy_ids]
    return spec
}

/**
 * Every dataset's default panels in one shipped order: by declared `order`, then declaration order
 * across datasets. An application whose panels span datasets can keep the order its layout had.
 */
export function orderedDefaults(datasets: readonly DatasetDescriptor[]): PanelSpec[] {
    return datasets
        .flatMap((dataset) => dataset.panels.map((panel) => ({ panel, spec: panelSpec(dataset, panel) })))
        .map((entry, index) => ({ ...entry, index }))
        .sort((a, b) => a.panel.order - b.panel.order || a.index - b.index)
        .map((entry) => entry.spec)
}

/** An imported panel, as the import operation answers it. */
export interface ImportedPanel {
    table: string
    title: string
    config: Record<string, unknown>
}

/**
 * The import operation's answer: each panel names a dataset this discovery described. A panel on a
 * dataset this console did not load is dropped by the caller, not here — its data may load next time.
 */
export function parseImports(value: unknown, known: ReadonlySet<string>): ImportedPanel[] {
    if (!isRecord(value) || !Array.isArray(value.panels) || value.panels.length > MAX_IMPORTED_PANELS) {
        throw new Error('the layout import answer is incompatible — restart the project and reload this page')
    }
    return value.panels.map((panel): ImportedPanel => {
        if (!isRecord(panel) || typeof panel.dataset !== 'string' || !known.has(panel.dataset)) throw new Error('the layout import names an unknown dataset')
        if (typeof panel.title !== 'string' || panel.title.length === 0 || panel.title.length > 160) throw new Error('the layout import has an invalid title')
        if (!isRecord(panel.config)) throw new Error('the layout import has an invalid panel config')
        return { table: panel.dataset, title: panel.title, config: panel.config }
    })
}

function formatMetric(value: number | null, format: MetricFormat): string {
    if (value === null) return 'unknown'
    if (format === 'currency_usd') return `$${value.toFixed(2)}`
    if (format === 'percent') return `${Math.round(value * 100)}%`
    if (format === 'duration_ms') return `${Math.round(value).toLocaleString()} ms`
    return Number.isInteger(value) ? value.toLocaleString() : value.toFixed(2)
}

/** One dataset in one status clause: size, its metrics, and — loudly — whatever is partial. */
export function describeAnswer(dataset: DatasetDescriptor, answer: DatasetAnswer): { text: string; warn: boolean } {
    const { stats } = answer
    const parts = [`${dataset.title}: ${stats.returned_rows.toLocaleString()} rows`]
    for (const metric of dataset.metrics) {
        if (metric.id in answer.metrics) parts.push(`${formatMetric(answer.metrics[metric.id], metric.format)} ${metric.title}`)
    }
    if (stats.truncated) {
        const total = stats.total_rows === null ? '' : ` of ${stats.total_rows.toLocaleString()}`
        parts.push(`TRUNCATED at ${stats.limit.toLocaleString()} rows${total}`)
    }
    if (!stats.complete) parts.push(`INCOMPLETE: ${stats.stop_reason ?? 'stopped early'} — totals cover only what was read`)
    return { text: parts.join(' · '), warn: stats.truncated || !stats.complete }
}

async function failureOf(response: Response): Promise<string> {
    const body: unknown = await response.json().catch(() => null)
    const detail = isRecord(body) && typeof body.detail === 'string' ? body.detail : `HTTP ${response.status}`
    const error = isRecord(body) && typeof body.error === 'string' ? body.error : null
    if (error === 'provider_failed' || error === 'provider_contract') return `provider failed — ${detail}`
    if (error === 'import_failed' || error === 'import_contract') return `layout import failed — ${detail}`
    if (error === 'provider_timeout' || error === 'import_timeout') return 'provider timed out'
    if (response.status === 403) return `access refused — ${detail}`
    return detail
}

/** What "About this data" says about the datasets on screen: the application's own words. */
export interface DatasetGuide {
    id: string
    title: string
    description: string
    columns: { name: string; title: string; description: string }[]
}

let described: readonly DatasetGuide[] = []

/** The datasets the last completed load described — empty until one does, or for a project with none. */
export function describedDatasets(): readonly DatasetGuide[] {
    return described
}

function guideOf(dataset: DatasetDescriptor): DatasetGuide {
    return {
        id: dataset.id,
        title: dataset.title,
        description: dataset.description,
        columns: dataset.columns.map(({ name, title, description }) => ({ name, title, description })),
    }
}

/** The application's configured datasets, for any project that announced them. */
export const datasetSource: AnalyticsSource = {
    id: 'datasets',
    async load(project, signal, scope = UNSCOPED): Promise<SourceLoad | null> {
        if (!project.datasets) {
            described = []
            return null
        }
        const response = await fetch(datasetsPath(project.name), { signal })
        // A project that stopped serving datasets since its announcement has none to show.
        if (response.status === 404) return null
        if (!response.ok) return { tables: [], defaults: [], summary: `datasets unavailable — ${await failureOf(response)}`, warn: true }
        let discovery: Discovery
        try {
            discovery = parseDiscovery(await response.json())
        } catch (cause) {
            return { tables: [], defaults: [], summary: `datasets unavailable — ${messageOf(cause)}`, warn: true }
        }
        const clauses: { text: string; warn: boolean }[] = discovery.rejected.map((rejected) => ({
            text: `dataset ${rejected.id} is incompatible: ${rejected.reason}`,
            warn: true,
        }))
        if (discovery.presetError) clauses.push({ text: `the shipped Insights layout is unreadable: ${discovery.presetError}`, warn: true })
        const load: SourceLoad = {
            tables: [],
            defaults: [],
            summary: null,
            warn: false,
            outcomes: [],
            readiness: discovery.readiness,
            preset: discovery.preset,
            agents: [],
        }
        const loaded: DatasetDescriptor[] = []
        const now = new Date()
        const answers = await Promise.all(
            discovery.datasets.map(async (dataset) => {
                const scoped = scopeDataset(dataset, scope, now)
                return { dataset, scoped, read: await readDataset(project.name, dataset, scoped.filters, signal) }
            })
        )
        const agents = new Set<string>()
        for (const { dataset, scoped, read } of answers) {
            if ('error' in read) {
                clauses.push({ text: `${dataset.title}: ${read.error}`, warn: true })
                load.outcomes!.push(outcomeOf(dataset, read, undefined, scoped.note))
                continue
            }
            for (const row of read.answer.rows) if (typeof row.agent === 'string' && row.agent) agents.add(row.agent)
            const rows = scopeRows(read.answer.rows, scoped.columns, scope, scoped.note, now)
            const table = { ...datasetTable(dataset, { ...read.answer, rows }), scope: scoped.note }
            table.requery = async (link: LinkFilter[], drillSignal: AbortSignal) => {
                const filters = [...scoped.filters, ...link.map(([column, op, value]) => ({ column, op, value }))]
                const again = await readDataset(project.name, dataset, filters, drillSignal)
                if ('error' in again) return { table: { ...table, rows: [] }, outcome: outcomeOf(dataset, again, undefined, scoped.note) }
                const narrowed = scopeRows(again.answer.rows, scoped.columns, scope, scoped.note, new Date())
                return { table: { ...table, rows: narrowed, requery: undefined }, outcome: outcomeOf(dataset, again, narrowed, scoped.note) }
            }
            load.tables.push(table)
            load.outcomes!.push(outcomeOf(dataset, read, rows, scoped.note))
            loaded.push(dataset)
            clauses.push(describeAnswer(dataset, read.answer))
            const unreached = describeScopeNote(dataset.title, scoped.note)
            if (unreached) clauses.push({ text: unreached, warn: true })
        }
        load.agents = [...agents]
        load.defaults = orderedDefaults(loaded)
        if (!signal.aborted) described = discovery.datasets.map(guideOf)
        if (discovery.imports) {
            const known = new Set(discovery.datasets.map((dataset) => dataset.id))
            load.importPanels = async () => {
                const reply = await fetch(datasetImportsPath(project.name))
                if (reply.status === 404) return null
                if (!reply.ok) throw new Error(await failureOf(reply))
                return parseImports(await reply.json(), known)
            }
        }
        load.summary = clauses.length ? clauses.map((clause) => clause.text).join(' · ') : null
        load.warn = clauses.some((clause) => clause.warn)
        return load
    },
}
