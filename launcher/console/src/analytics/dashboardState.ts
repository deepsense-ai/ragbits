export type SavedTableName = 'conversations' | 'turns' | 'annotations' | 'subagents' | 'business_turns' | 'business_llm_calls' | 'business_tools' | 'business_annotations'

export interface SavedPanelLayout {
    id: string
    title: string
    table: SavedTableName
    config: Record<string, unknown>
    x?: number
    y?: number
    w?: number
    h?: number
}

export interface SavedDashboardLayout {
    version: 2
    panels: SavedPanelLayout[]
}

export type ParsedSavedLayout = SavedDashboardLayout | { version: 1; configs: Record<string, Record<string, unknown>> }

function isRecord(value: unknown): value is Record<string, unknown> {
    return value !== null && typeof value === 'object' && !Array.isArray(value)
}

const TABLES = new Set<SavedTableName>(['conversations', 'turns', 'annotations', 'subagents', 'business_turns', 'business_llm_calls', 'business_tools', 'business_annotations'])

function optionalCoordinate(value: unknown, minimum: number): boolean {
    return value === undefined || (Number.isInteger(value) && (value as number) >= minimum)
}

function isSavedPanel(value: unknown): value is SavedPanelLayout {
    return (
        isRecord(value) &&
        typeof value.id === 'string' &&
        value.id.length > 0 &&
        typeof value.title === 'string' &&
        value.title.length > 0 &&
        typeof value.table === 'string' &&
        TABLES.has(value.table as SavedTableName) &&
        isRecord(value.config) &&
        optionalCoordinate(value.x, 0) &&
        optionalCoordinate(value.y, 0) &&
        optionalCoordinate(value.w, 1) &&
        optionalCoordinate(value.h, 1)
    )
}

export function parseSavedLayout(raw: string): ParsedSavedLayout | null {
    let parsed: unknown
    try {
        parsed = JSON.parse(raw)
    } catch {
        return null
    }
    return parseLayoutValue(parsed)
}

/** The same validation for a layout that arrived as a parsed value — from the launcher's store. */
export function parseLayoutValue(parsed: unknown): ParsedSavedLayout | null {
    if (!isRecord(parsed)) return null
    if (parsed.version === 2 && Array.isArray(parsed.panels)) {
        if (!parsed.panels.every(isSavedPanel)) return null
        const ids = parsed.panels.map((panel) => panel.id)
        return new Set(ids).size === ids.length ? (parsed as unknown as SavedDashboardLayout) : null
    }
    if (Object.values(parsed).some((config) => !isRecord(config))) return null
    return { version: 1, configs: parsed as Record<string, Record<string, unknown>> }
}

/** What the launcher holds for this operator and this project. Either half may be absent. */
export interface StoredLayouts {
    personal: ParsedSavedLayout | null
    main: ParsedSavedLayout | null
}

/**
 * Which scopes the launcher holds something under — *valid or not*, which is why this is separate
 * from [`StoredLayouts`].
 *
 * An unreadable layout resolves to `null` so the panels fall through to the next candidate, but it
 * is still a file entry the operator has to be able to delete. Keyed off presence, `reset` stays
 * available and can clear it; keyed off `StoredLayouts`, an unreadable layout would be permanent.
 */
export interface HeldLayouts {
    personal: boolean
    main: boolean
}

/** Which of the four candidates the panels on screen came from — what the toolbar badge names. */
export type LayoutSource = 'personal' | 'browser' | 'main' | 'shipped'

/**
 * Resolve one layout out of the candidates, in precedence order:
 *
 * 1. this operator's own layout, saved on the launcher;
 * 2. the copy in this browser's storage — written before the launcher stored layouts at all, so it
 *    stands in for a personal layout the operator did arrange, just somewhere else;
 * 3. the project's shared layout, whatever an operator last published as the starting point;
 * 4. nothing, meaning the dashboard's shipped panels.
 *
 * `shipped` returns a null layout rather than the coded panels: the caller owns those, and building
 * them needs a payload this function has no business seeing.
 */
export function resolveLayout(
    layouts: StoredLayouts,
    browser: ParsedSavedLayout | null
): { layout: ParsedSavedLayout | null; source: LayoutSource } {
    if (layouts.personal) return { layout: layouts.personal, source: 'personal' }
    if (browser) return { layout: browser, source: 'browser' }
    if (layouts.main) return { layout: layouts.main, source: 'main' }
    return { layout: null, source: 'shipped' }
}

/**
 * What the toolbar's layout badge is reporting: which candidate won, or why none could.
 *
 * A discriminant rather than the wording, so the copy stays with the markup in `dashboard.ts`.
 */
export type LayoutBadge = LayoutSource | 'unavailable' | 'unreadable'

/**
 * Three failures otherwise read as "shipped layout": nothing saved, a store that could not be
 * reached, and a saved layout that is there but unparseable. Only the last has a remedy — `reset`
 * — so it has to be distinguishable from an operator who simply never saved anything.
 *
 * Only a layout that would otherwise have *won* earns the warning. A personal layout always would
 * have, being top of the precedence order; the project's only when nothing outranked it, which is
 * exactly when resolution fell through to the shipped panels.
 */
export function layoutBadge(
    resolution: LayoutSource,
    layouts: StoredLayouts,
    held: HeldLayouts,
    storeReadable: boolean
): LayoutBadge {
    if (!storeReadable) return 'unavailable'
    if (held.personal && layouts.personal === null) return 'unreadable'
    if (held.main && layouts.main === null && resolution === 'shipped') return 'unreadable'
    return resolution
}

/**
 * Which reset controls have something to forget.
 *
 * Keyed off what is *held* rather than what parsed, so a stored layout too corrupt to use can still
 * be deleted rather than being stuck there for good. "Reset mine" also answers for this browser's
 * legacy copy, which outranks the project layout and so has to go with it.
 */
export function resettable(held: HeldLayouts, browserCopy: boolean): HeldLayouts {
    return { personal: held.personal || browserCopy, main: held.main }
}

export function assertCurrentAnalyticsPayload(value: unknown): void {
    const current =
        isRecord(value) &&
        isRecord(value.stats) &&
        isRecord(value.totals) &&
        Array.isArray(value.dimensions) &&
        Array.isArray(value.label_columns) &&
        Array.isArray(value.conversations) &&
        Array.isArray(value.turns) &&
        Array.isArray(value.annotations) &&
        Array.isArray(value.subagents)
    if (!current) {
        throw new Error('incompatible analytics payload — restart the project and reload this page')
    }
}

export interface LoadAttempt {
    generation: number
    signal: AbortSignal
}

export class LoadCoordinator {
    private generation = 0
    private controller: AbortController | null = null

    begin(): LoadAttempt {
        this.controller?.abort()
        this.controller = new AbortController()
        return { generation: ++this.generation, signal: this.controller.signal }
    }

    isCurrent(attempt: LoadAttempt): boolean {
        return attempt.generation === this.generation && !attempt.signal.aborted
    }
}
