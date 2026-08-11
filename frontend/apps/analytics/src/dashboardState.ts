export type SavedTableName = 'conversations' | 'turns' | 'annotations' | 'subagents'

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

const TABLES = new Set<SavedTableName>(['conversations', 'turns', 'annotations', 'subagents'])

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
    if (!isRecord(parsed)) return null
    if (parsed.version === 2 && Array.isArray(parsed.panels)) {
        if (!parsed.panels.every(isSavedPanel)) return null
        const ids = parsed.panels.map((panel) => panel.id)
        return new Set(ids).size === ids.length ? (parsed as unknown as SavedDashboardLayout) : null
    }
    if (Object.values(parsed).some((config) => !isRecord(config))) return null
    return { version: 1, configs: parsed as Record<string, Record<string, unknown>> }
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
