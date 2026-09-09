/**
 * Pure state helpers for the analytics dashboard.
 *
 * Everything here is deliberately free of Perspective, GridStack and the DOM, so it
 * can be unit-tested — the imperative dashboard module itself cannot be, since
 * Perspective's WASM engine does not run under jsdom.
 */

export const TABLE_NAMES = [
  'turns',
  'llm_calls',
  'tools',
  'annotations',
] as const

export type TableName = (typeof TABLE_NAMES)[number]

/**
 * Tables the payload no longer carries, still accepted in a stored layout.
 *
 * Someone who saved a dashboard before a table was retired must not lose the whole
 * thing over one stale panel — and `parseSavedLayout` rejects the entire document if
 * any panel fails, so silently dropping the name would do exactly that. Accepted
 * here, then filtered out at restore, so the rest of their layout survives.
 */
export const RETIRED_TABLE_NAMES = ['conversations'] as const

export type RetiredTableName = (typeof RETIRED_TABLE_NAMES)[number]

/** Whether a stored panel names a table this build still ships. */
export function isLiveTable(table: string): table is TableName {
  return TABLE_NAMES.includes(table as TableName)
}

/** Column type as declared by the backend, mirroring Perspective's own type names. */
export type ColumnType = 'string' | 'integer' | 'float' | 'datetime'

export interface SavedPanelLayout {
  id: string
  title: string
  /**
   * May name a retired table. A layout outlives the tables it was saved against,
   * and pretending otherwise here would push the lie into every caller.
   */
  table: TableName | RetiredTableName
  /** Exactly what `viewer.save()` returned. */
  config: Record<string, unknown>
  /** Exactly what `grid.save(false)` returned for this widget. */
  x?: number
  y?: number
  w?: number
  h?: number
}

export interface SavedDashboardLayout {
  version: 1
  panels: SavedPanelLayout[]
}

export interface DashboardLayouts {
  personal: SavedDashboardLayout | null
  main: SavedDashboardLayout | null
  /** Who last wrote the shared layout, and when. Absent until the API reports it. */
  mainUpdatedBy?: string | null
  mainUpdatedAt?: string | null
}

/** Which of the three layouts the dashboard is currently showing. */
export const LAYOUT_SOURCES = ['personal', 'main', 'default'] as const

export type LayoutSource = (typeof LAYOUT_SOURCES)[number]

export function parseLayoutSource(raw: string | null): LayoutSource | null {
  return LAYOUT_SOURCES.includes(raw as LayoutSource)
    ? (raw as LayoutSource)
    : null
}

/** The source to show when the user has expressed no preference. */
export function defaultLayoutSource(layouts: DashboardLayouts): LayoutSource {
  if (layouts.personal) return 'personal'
  if (layouts.main) return 'main'
  return 'default'
}

/**
 * Resolve a preferred source against what actually exists.
 *
 * A preference outlives the layout it names — someone else can delete the main
 * layout, and your own is gone the moment you delete it — so a preference that no
 * longer resolves falls back rather than showing an empty dashboard.
 */
export function effectiveLayoutSource(
  layouts: DashboardLayouts,
  preferred: LayoutSource | null,
): LayoutSource {
  if (preferred === 'default') return 'default'
  if (preferred === 'personal' && layouts.personal) return 'personal'
  if (preferred === 'main' && layouts.main) return 'main'
  return defaultLayoutSource(layouts)
}

export function layoutForSource(
  layouts: DashboardLayouts,
  source: LayoutSource,
): SavedDashboardLayout | null {
  if (source === 'personal') return layouts.personal
  if (source === 'main') return layouts.main
  return null
}

const LAYOUT_VERSION = 1

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isCoordinate(value: unknown): boolean {
  return (
    value === undefined ||
    (typeof value === 'number' && Number.isInteger(value) && value >= 0)
  )
}

function isPanel(value: unknown): value is SavedPanelLayout {
  if (!isRecord(value)) return false
  if (typeof value.id !== 'string' || value.id === '') return false
  if (typeof value.title !== 'string') return false
  if (
    !isLiveTable(value.table as string) &&
    !RETIRED_TABLE_NAMES.includes(value.table as RetiredTableName)
  ) {
    return false
  }
  if (!isRecord(value.config)) return false
  return (['x', 'y', 'w', 'h'] as const).every((key) =>
    isCoordinate(value[key]),
  )
}

/**
 * Validate a stored layout document.
 *
 * Returns null for anything that is not a complete, current-version layout with
 * unique panel ids. The caller deletes the key on null rather than tolerating a
 * partially-valid value: a corrupt layout that half-restores is far harder to
 * recognise than a dashboard that came back with its shipped panels.
 */
export function parseSavedLayout(
  raw: string | null,
): SavedDashboardLayout | null {
  if (!raw) return null
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return null
  }
  if (!isRecord(parsed) || parsed.version !== LAYOUT_VERSION) return null
  if (!Array.isArray(parsed.panels) || !parsed.panels.every(isPanel))
    return null
  const panels = parsed.panels as SavedPanelLayout[]
  const ids = new Set(panels.map((panel) => panel.id))
  if (ids.size !== panels.length) return null
  return { version: LAYOUT_VERSION, panels }
}

/** Serialize a layout document for storage. */
export function serializeLayout(panels: SavedPanelLayout[]): string {
  return JSON.stringify(createLayout(panels))
}

/** Build the document sent to layout persistence. */
export function createLayout(panels: SavedPanelLayout[]): SavedDashboardLayout {
  return { version: LAYOUT_VERSION, panels }
}

export interface AnalyticsPayload {
  scope: { limit: number }
  dimensions: string[]
  label_columns: string[]
  schemas: Record<TableName, Record<string, ColumnType>>
  stats: {
    returned_rows: Record<TableName, number>
    returned_total: number
    limit: number
    truncated: boolean
    summary_complete: boolean
    orphaned_annotations: number
  }
  summary: {
    total_conversations: number
    /** Those the fact tables contain — the rest predate statistics collection. */
    measured_conversations: number
    /** Chat turns only — the coverage denominator, see `stats_coverage`. */
    chat_turns: number
    /** Measured turns across every surface. */
    turns_with_stats: number
    chat_turns_with_stats: number
    /** Slack threads and scheduled tasks, counted by session key. */
    non_chat_sessions: number
    /**
     * Chat measured turns over chat total turns, or null when the ratio is not
     * defined (no turns yet, or measurements that outlived the turns they
     * measured). Non-chat surfaces have no equivalent denominator, so they are
     * reported as a session count instead of folded in here.
     */
    stats_coverage: number | null
    total_tokens: number
    total_cost: number | null
    priced_turns: number
    unpriced_calls: number
    total_tool_calls: number
    annotated_conversations: number
    /** Distinct turns carrying at least one label. */
    annotated_turns: number
    annotation_rows: number
    /**
     * Labelled turns over measured turns, or null when the ratio is not defined —
     * labels are kept past retention while the turns they describe are purged, so
     * the numerator can legitimately exceed the denominator.
     */
    annotation_coverage: number | null
    first_measured_at: string | null
    last_measured_at: string | null
  }
  turns: Record<string, unknown>[]
  llm_calls: Record<string, unknown>[]
  tools: Record<string, unknown>[]
  annotations: Record<string, unknown>[]
}

/**
 * Fail fast on a payload from a mismatched backend.
 *
 * The dashboard, its endpoint and the browser's cached bundle are three artifacts
 * that deploy separately, so a contract change can leave them disagreeing. Failing
 * here with an actionable message beats failing somewhere inside Perspective's WASM
 * with one that is not.
 */
export function assertCurrentAnalyticsPayload(
  value: unknown,
): asserts value is AnalyticsPayload {
  const current =
    isRecord(value) &&
    isRecord(value.stats) &&
    isRecord(value.summary) &&
    isRecord(value.schemas) &&
    Array.isArray(value.dimensions) &&
    Array.isArray(value.label_columns) &&
    TABLE_NAMES.every((table) => Array.isArray(value[table]))
  if (!current) {
    throw new Error(
      'incompatible analytics payload — redeploy the backend and hard-reload this page',
    )
  }
}

/** The columns of a table that must reach Perspective as real `Date` objects. */
export function dateColumns(schema: Record<string, ColumnType>): string[] {
  return Object.entries(schema)
    .filter(([, type]) => type === 'datetime')
    .map(([column]) => column)
}

export interface LoadAttempt {
  generation: number
  signal: AbortSignal
}

/**
 * Serializes overlapping loads.
 *
 * A reload started while another is still running must not paint the older
 * result. Every `await` in the load path is followed by an `isCurrent` check, and
 * a superseded attempt drops what it built instead of racing the newer one into
 * the grid.
 */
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

  abort(): void {
    this.controller?.abort()
    this.controller = null
  }
}
