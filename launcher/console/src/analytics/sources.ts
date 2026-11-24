/**
 * What the analytics page reads from: sources, each loading tables and the panels a fresh dashboard
 * opens with.
 *
 * The dashboard engine (`dashboard.ts`) knows no domain. It creates one Perspective table per
 * {@link LoadedTable}, offers each in "Add panel", builds the shipped layout from every source's
 * defaults and joins their summaries into the status line. Which sources exist is the page's
 * composition (`defaultSources.ts`): the native conversation read model (`nativeSource.ts`) and the
 * application's configured datasets, described by the project (`datasets.ts`).
 *
 * A table's key is what a saved layout stores in `panel.table`, so keys are durable: the native
 * names are the ones layouts already hold, and a dataset's key is its namespaced id, which contains
 * a dot and so can never collide with them. A dataset that replaced an older table declares that
 * table's key (`legacyTables`), and a saved panel naming it resolves to the dataset *at lookup*:
 * the stored key is never rewritten, so a rolled-back console still reads the layout it wrote.
 */

import type { LinkFilter, ModuleReadiness } from '../insights/contract'
import { UNSCOPED, type PageScope, type ScopeNote } from './scope'

/** A column type Perspective accepts in a schema. */
export type ColumnType = 'string' | 'integer' | 'float' | 'boolean' | 'datetime'

/** Where a row names a conversation the console can open. */
export interface ConversationLink {
    tenantColumn: string
    idColumn: string
}

export interface LoadedTable {
    /**
     * Keys an older page saved panels under for this data, declared by the application. Resolved to
     * this table when a layout is drawn; never offered in "Add panel", never written over.
     */
    legacyTables?: string[]
    /** The durable table key a saved panel names. */
    key: string
    /** What "Add panel" calls it. */
    title: string
    schema: Record<string, ColumnType>
    rows: Record<string, unknown>[]
    /**
     * Let Perspective infer column types from non-empty rows instead of creating the table from
     * `schema` first. The native payload carries per-project label columns its static schema does
     * not list, so it keeps the inference it always used; declared datasets never infer.
     */
    inferFromRows?: boolean
    /** Offered first in a panel's group-by and split-by pickers. */
    preferredColumns?: string[]
    conversationLink?: ConversationLink
    /** Which server-side filter operators each column accepts — a dataset's declaration. */
    serverFilters?: Record<string, readonly string[]>
    /** How the page scope reached this table, when one was asked for. */
    scope?: ScopeNote
    /**
     * Read this table again with server-side filters, for a drill-in: the same dataset, narrowed
     * by its provider. Only a table whose source can filter offers it.
     */
    requery?: (filters: LinkFilter[], signal: AbortSignal) => Promise<{ table: LoadedTable; outcome: SourceOutcome }>
}

/**
 * What one table's read came to, for the Insights summary: the provider's population metrics and
 * completeness, or the failure — kept apart from a table that is simply not offered, so a failed
 * provider never reads as missing data.
 */
export interface SourceOutcome {
    key: string
    title: string
    state: 'loaded' | 'failed'
    /** The failure, in words, when `state` is `failed`. */
    error?: string
    rows?: Record<string, unknown>[]
    /** Population metrics the answering side computed over what it scanned; `null` is unknown. */
    metrics?: Record<string, number | null>
    stats?: {
        returned_rows: number
        limit?: number
        truncated: boolean
        complete: boolean
        total_rows: number | null
        stop_reason: string | null
    }
    scope?: ScopeNote
}

/** The application's shipped Insights layout (`analytics(insights=InsightsLayout(...))`). */
export interface ShippedPreset {
    title: string
    /** Panel ids in order: native ids, and `dataset/panel` for a dataset's default panel. */
    panels: string[]
    /** Whether the unnamed default panels follow the named ones. */
    rest: boolean
}

/** A panel as a layout describes it: which table, what the viewer shows, where it sits. */
export interface PanelSpec {
    id: string
    title: string
    table: string
    config: Record<string, unknown>
    x?: number
    y?: number
    w?: number
    h?: number
    /** Ids an older page saved this shipped panel under — how such a saved panel finds its fallback. */
    legacyIds?: string[]
}

/** One source's contribution to one load. A source that has nothing for a project returns `null`. */
export interface SourceLoad {
    tables: LoadedTable[]
    defaults: PanelSpec[]
    /** One clause-per-fact line for the status summary; `null` says nothing. */
    summary: string | null
    /** The summary describes something the reader must not miss: truncation, a failure. */
    warn: boolean
    /** `"host"` when the answering side holds the transcript rows can be opened into. */
    conversationReader?: string
    /** Panels saved by an older page this source can bring into the current layout. */
    importPanels?: () => Promise<{ table: string; title: string; config: Record<string, unknown> }[] | null>
    /** Each table's read, loaded or failed. */
    outcomes?: SourceOutcome[]
    /** The Analytics module's own `insights` readiness block, when this source read it. */
    readiness?: ModuleReadiness | null
    /** The application's shipped Insights layout, when it configured one. */
    preset?: ShippedPreset
    /** Agents the source's rows name — what the page's agent picker offers. */
    agents?: string[]
}

/** What discovery learned about a project from its public feature announcement. */
export interface ProjectCapabilities {
    name: string
    /** The native conversation read model is served (`features.analytics.panel.native`, default on). */
    native: boolean
    /** The project announced application datasets; their definitions need an authenticated read. */
    datasets: boolean
}

export interface AnalyticsSource {
    /** Stable, for logs and tests. */
    id: string
    /** `scope` is the page's agent and time window; a source applies what it can and notes the rest. */
    load(project: ProjectCapabilities, signal: AbortSignal, scope?: PageScope): Promise<SourceLoad | null>
}

/** A failure message, from whatever was thrown. */
export function messageOf(cause: unknown): string {
    return cause instanceof Error ? cause.message : String(cause)
}

/**
 * Timestamps arrive as RFC 3339 strings. Perspective infers a column's type from its values, and a
 * string stays a string — which silently costs every time axis, every date bucket and every range
 * filter. Handing it real `Date` objects is what makes those columns datetimes.
 */
export function withRealDates(rows: Record<string, unknown>[], columns: Iterable<string>): Record<string, unknown>[] {
    const dated = [...columns]
    return rows.map((row) => {
        const copy: Record<string, unknown> = { ...row }
        for (const column of dated) {
            const value = copy[column]
            if (typeof value === 'string') copy[column] = new Date(value)
        }
        return copy
    })
}

/** The columns of a schema that must reach Perspective as `Date` objects. */
export function datetimeColumns(schema: Record<string, ColumnType>): string[] {
    return Object.entries(schema)
        .filter(([, type]) => type === 'datetime')
        .map(([column]) => column)
}

/**
 * Which columns a panel offers, in the order that makes them findable: the table's preferred columns
 * first — for the native tables, the annotation labels someone came to slice by — then the rest
 * alphabetically.
 */
export function columnsOf(table: LoadedTable): string[] {
    const all = [...new Set([...Object.keys(table.schema), ...table.rows.flatMap((row) => Object.keys(row))])]
    const preferred = (table.preferredColumns ?? []).filter((column) => all.includes(column))
    const rest = all.filter((column) => !preferred.includes(column)).sort()
    return [...preferred, ...rest]
}

/**
 * Every source's contribution to one load, in parallel. A source that throws becomes a warning
 * clause naming it — one unreachable source must not cost the reader every other source's panels.
 * An abort is not a failure to report: it is rethrown for the load that was superseded.
 */
export async function loadSources(
    sources: readonly AnalyticsSource[],
    project: ProjectCapabilities,
    signal: AbortSignal,
    scope: PageScope = UNSCOPED
): Promise<SourceLoad[]> {
    const settled = await Promise.all(
        sources.map(async (source): Promise<SourceLoad | null> => {
            try {
                return await source.load(project, signal, scope)
            } catch (cause) {
                if (signal.aborted) throw cause
                const label = source.id === 'native' ? 'conversation analytics' : source.id
                return { tables: [], defaults: [], summary: `${label} unavailable — ${messageOf(cause)}`, warn: true }
            }
        })
    )
    return settled.filter((outcome): outcome is SourceLoad => outcome !== null)
}

export interface CombinedLoad {
    tables: LoadedTable[]
    /** Every source's shipped panels, in source order, on tables this load has. */
    defaults: PanelSpec[]
    /** A saved table key an application retired, to the loaded table that now answers it. */
    aliases: ReadonlyMap<string, string>
    status: string
    /** Only what the reader must not miss — a truncated source, a failed one, a conflict. */
    warnings: string[]
    warn: boolean
    conversationReader: string | undefined
    importers: NonNullable<SourceLoad['importPanels']>[]
    outcomes: SourceOutcome[]
    /** The Analytics module's readiness: a block, `null` when discovery answered without one,
     *  `undefined` when no source read discovery. */
    readiness: ModuleReadiness | null | undefined
    preset: ShippedPreset | undefined
    agents: string[]
}

/**
 * One load, as the dashboard draws it. A table key two sources both claim keeps the first: keys are
 * what layouts store, so a later source must not silently swap the data under a saved panel. The
 * same rule holds for a retired key: it may not shadow a table this load has, and the first table
 * to claim it keeps it — either conflict is said in the status line, never resolved silently.
 */
export function combineLoads(outcomes: readonly SourceLoad[]): CombinedLoad {
    const tables: LoadedTable[] = []
    const clauses: string[] = []
    const warnings: string[] = []
    const keys = new Set<string>()
    let conflict = false
    for (const outcome of outcomes) {
        for (const table of outcome.tables) {
            if (keys.has(table.key)) {
                const clause = `table ${table.key} is offered twice; the first source's is shown`
                clauses.push(clause)
                warnings.push(clause)
                conflict = true
                continue
            }
            keys.add(table.key)
            tables.push(table)
        }
        if (outcome.summary) clauses.push(outcome.summary)
        if (outcome.summary && outcome.warn) warnings.push(outcome.summary)
    }
    const aliases = new Map<string, string>()
    for (const table of tables) {
        for (const legacy of table.legacyTables ?? []) {
            const claimed = aliases.get(legacy)
            if (keys.has(legacy) || (claimed !== undefined && claimed !== table.key)) {
                const clause = keys.has(legacy)
                    ? `saved table ${legacy} is still loaded itself; ${table.key} does not replace it`
                    : `saved table ${legacy} is claimed by ${claimed} and ${table.key}; ${claimed} is used`
                clauses.push(clause)
                warnings.push(clause)
                conflict = true
                continue
            }
            aliases.set(legacy, table.key)
        }
    }
    const preset = outcomes.find((outcome) => outcome.preset !== undefined)?.preset
    const defaults = outcomes.flatMap((outcome) => outcome.defaults).filter((panel) => keys.has(panel.table))
    return {
        tables,
        defaults: preset ? applyPreset(defaults, preset) : defaults,
        aliases,
        status: clauses.join(' · '),
        warnings,
        warn: outcomes.some((outcome) => outcome.warn) || conflict,
        conversationReader: outcomes.find((outcome) => outcome.conversationReader !== undefined)?.conversationReader,
        importers: outcomes.flatMap((outcome) => (outcome.importPanels ? [outcome.importPanels] : [])),
        outcomes: outcomes.flatMap((outcome) => outcome.outcomes ?? []),
        readiness: outcomes.find((outcome) => outcome.readiness !== undefined)?.readiness,
        preset,
        agents: [...new Set(outcomes.flatMap((outcome) => outcome.agents ?? []))].sort(),
    }
}

/**
 * The shipped panels in the application's preset order: the named ones first, as named — a name
 * whose panel did not load this time (its extension is off) is skipped — then, unless the preset
 * says otherwise, every other default panel in its usual order.
 */
export function applyPreset(defaults: readonly PanelSpec[], preset: ShippedPreset): PanelSpec[] {
    const byId = new Map(defaults.map((panel) => [panel.id, panel]))
    const named = preset.panels.flatMap((id) => (byId.has(id) ? [byId.get(id)!] : []))
    if (!preset.rest) return named
    const chosen = new Set(named)
    return [...named, ...defaults.filter((panel) => !chosen.has(panel))]
}

/** The loaded table a saved key reads: itself, or the table that declared it retired. */
export function resolveTableKey(aliases: ReadonlyMap<string, string>, key: string): string {
    return aliases.get(key) ?? key
}

/**
 * The shipped panels by every id a saved panel may hold for them — current and declared legacy ids —
 * so a saved panel restores its shipped config as the fallback when its own no longer applies.
 */
export function defaultsById(defaults: readonly PanelSpec[]): Map<string, PanelSpec> {
    const byId = new Map<string, PanelSpec>()
    for (const panel of defaults) byId.set(panel.id, panel)
    for (const panel of defaults) {
        for (const legacy of panel.legacyIds ?? []) if (!byId.has(legacy)) byId.set(legacy, panel)
    }
    return byId
}
