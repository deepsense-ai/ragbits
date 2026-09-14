/**
 * What the analytics page reads from: sources, each loading tables and the panels a fresh dashboard
 * opens with.
 *
 * The dashboard engine (`dashboard.ts`) knows no domain. It creates one Perspective table per
 * {@link LoadedTable}, offers each in "Add panel", builds the shipped layout from every source's
 * defaults and joins their summaries into the status line. Which sources exist is the page's
 * composition (`defaultSources.ts`):
 *
 * - the native conversation read model (`nativeSource.ts`),
 * - the historical/channel compatibility adapter (`../businessAnalytics/source.ts`), kept so saved
 *   `business_*` panels and layouts go on working until the application serves those as datasets,
 * - the application's configured datasets, described by the project (`datasets.ts`).
 *
 * A table's key is what a saved layout stores in `panel.table`, so keys are durable: the native and
 * compatibility names are the ones layouts already hold, and a dataset's key is its namespaced id,
 * which contains a dot and so can never collide with either.
 */

/** A column type Perspective accepts in a schema. */
export type ColumnType = 'string' | 'integer' | 'float' | 'boolean' | 'datetime'

/** Where a row names a conversation the console can open. */
export interface ConversationLink {
    tenantColumn: string
    idColumn: string
}

export interface LoadedTable {
    /** Old durable keys resolved without rewriting the saved layout; supports rollback. */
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
}

/** One source's contribution to one load. A source that has nothing for a project returns `null`. */
export interface SourceLoad {
    tables: LoadedTable[]
    defaults: PanelSpec[]
    /** One clause-per-fact line for the status summary; `null` says nothing. */
    summary: string | null
    /** The summary describes something the reader must not miss: truncation, a failure. */
    warn: boolean
    /** `"aggregate"` when the launcher holds a transcript copy to open rows into. */
    conversationReader?: string
    /** Panels saved by an older page this source can bring into the current layout. */
    importPanels?: () => Promise<{ table: string; title: string; config: Record<string, unknown> }[] | null>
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
    load(project: ProjectCapabilities, signal: AbortSignal): Promise<SourceLoad | null>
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
export async function loadSources(sources: readonly AnalyticsSource[], project: ProjectCapabilities, signal: AbortSignal): Promise<SourceLoad[]> {
    const settled = await Promise.all(
        sources.map(async (source): Promise<SourceLoad | null> => {
            try {
                return await source.load(project, signal)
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
    status: string
    warn: boolean
    conversationReader: string | undefined
    importers: NonNullable<SourceLoad['importPanels']>[]
}

/**
 * One load, as the dashboard draws it. A table key two sources both claim keeps the first: keys are
 * what layouts store, so a later source must not silently swap the data under a saved panel.
 */
export function combineLoads(outcomes: readonly SourceLoad[]): CombinedLoad {
    const tables: LoadedTable[] = []
    const clauses: string[] = []
    const keys = new Set<string>()
    const replacements = new Map<string, LoadedTable>()
    for (const table of outcomes.flatMap((outcome) => outcome.tables)) {
        for (const key of table.legacyTables ?? []) {
            if (!['conversations', 'turns', 'annotations', 'subagents'].includes(key) && !replacements.has(key)) replacements.set(key, table)
        }
    }
    for (const outcome of outcomes) {
        for (const table of outcome.tables) {
            if (keys.has(table.key)) {
                clauses.push(`table ${table.key} is offered twice; the first source's is shown`)
                continue
            }
            keys.add(table.key)
            const replacement = replacements.get(table.key)
            tables.push(replacement ? { ...replacement, key: table.key, legacyTables: [] } : table)
        }
        if (outcome.summary) clauses.push(outcome.summary)
    }
    // Aliases remain usable even when the application has retired its old facts endpoint.
    // Persisted table keys and panel ids remain untouched, so rollback needs no data rewrite.
    for (const [key, table] of replacements) {
        if (!keys.has(key)) {
            keys.add(key)
            tables.push({ ...table, key, legacyTables: [] })
        }
    }
    return {
        tables,
        defaults: outcomes.flatMap((outcome) => outcome.defaults).filter((panel) => keys.has(panel.table)),
        status: clauses.join(' · '),
        warn: outcomes.some((outcome) => outcome.warn) || clauses.some((clause) => clause.includes('offered twice')),
        conversationReader: outcomes.find((outcome) => outcome.conversationReader !== undefined)?.conversationReader,
        importers: outcomes.flatMap((outcome) => (outcome.importPanels ? [outcome.importPanels] : [])),
    }
}
