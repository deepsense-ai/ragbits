/**
 * The page scope: one agent and one time window applied to every table the Analytics page loads.
 *
 * Applied the same way everywhere, and said where it cannot be: a dataset whose column accepts the
 * filter gets it server-side, so its provider's population metrics describe the scoped population;
 * a table that has the column but no server-side filter is narrowed in the browser over the rows it
 * returned (its provider totals stay unscoped, and the summary says so); a table without the column
 * is **unsupported** — shown whole, and marked, never silently narrowed or silently left wide.
 * Simulation runs have no agent: simulated traffic is not a production agent's.
 */

export type Since = 'all' | '24h' | '7d' | '30d' | '90d'

export interface PageScope {
    /** One agent's rows, or every agent's. */
    agent: string | null
    since: Since
}

export const UNSCOPED: PageScope = { agent: null, since: 'all' }

export const SINCE_LABELS: Record<Since, string> = {
    all: 'all time',
    '24h': 'last 24 hours',
    '7d': 'last 7 days',
    '30d': 'last 30 days',
    '90d': 'last 90 days',
}

const SINCE_HOURS: Record<Exclude<Since, 'all'>, number> = { '24h': 24, '7d': 24 * 7, '30d': 24 * 30, '90d': 24 * 90 }

export function parseSince(value: unknown): Since {
    return typeof value === 'string' && value in SINCE_LABELS ? (value as Since) : 'all'
}

/** The window's lower bound, or `null` for all time. */
export function sinceDate(since: Since, now: Date = new Date()): Date | null {
    if (since === 'all') return null
    return new Date(now.getTime() - SINCE_HOURS[since] * 3_600_000)
}

export function isScoped(scope: PageScope): boolean {
    return scope.agent !== null || scope.since !== 'all'
}

/**
 * How one filter of the scope reached one table: by its provider (`server`), over the returned rows
 * (`browser`), not at all because the table has no such column (`unsupported`), or not asked for.
 */
export type ScopeReach = 'server' | 'browser' | 'unsupported' | 'unused'

export interface ScopeNote {
    agent: ScopeReach
    time: ScopeReach
}

/** Which columns a table filters the scope by in the browser. */
export interface ScopeColumns {
    agentColumn?: string
    timeColumn?: string
}

function asTime(value: unknown): number | null {
    if (value instanceof Date) return value.getTime()
    if (typeof value === 'string') {
        const parsed = Date.parse(value)
        return Number.isNaN(parsed) ? null : parsed
    }
    return null
}

/**
 * The rows the scope keeps, for the filters that reach this table in the browser. A row with no
 * value in a filtered column is out: an unknown agent or an undated row is not "in the window".
 */
export function scopeRows(
    rows: Record<string, unknown>[],
    columns: ScopeColumns,
    scope: PageScope,
    note: ScopeNote,
    now: Date = new Date()
): Record<string, unknown>[] {
    const bound = sinceDate(scope.since, now)?.getTime() ?? null
    const byAgent = note.agent === 'browser' && scope.agent !== null && columns.agentColumn
    const byTime = note.time === 'browser' && bound !== null && columns.timeColumn
    if (!byAgent && !byTime) return rows
    return rows.filter((row) => {
        if (byAgent && row[columns.agentColumn!] !== scope.agent) return false
        if (byTime) {
            const at = asTime(row[columns.timeColumn!])
            if (at === null || at < bound!) return false
        }
        return true
    })
}

/** How the scope reaches a table that can only be filtered in the browser (the native facts). */
export function browserNote(scope: PageScope, columns: ScopeColumns): ScopeNote {
    return {
        agent: scope.agent === null ? 'unused' : columns.agentColumn ? 'browser' : 'unsupported',
        time: scope.since === 'all' ? 'unused' : columns.timeColumn ? 'browser' : 'unsupported',
    }
}

/**
 * The words for a table the scope did not fully reach — `null` when it reached it by its provider
 * or was not asked for. What the summary and the status line show, so nothing is narrowed or left
 * wide without the reader being told.
 */
export function describeScopeNote(title: string, note: ScopeNote | undefined): string | null {
    if (!note) return null
    const parts: string[] = []
    if (note.agent === 'unsupported') parts.push('no agent column — every agent shown')
    if (note.time === 'unsupported') parts.push('no time column — all time shown')
    const browser = [note.agent === 'browser' && 'agent', note.time === 'browser' && 'time'].filter(Boolean)
    if (browser.length) parts.push(`${browser.join(' and ')} filtered over the returned rows; totals are unscoped`)
    return parts.length ? `${title}: ${parts.join('; ')}` : null
}
