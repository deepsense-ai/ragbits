/**
 * The Insights contract (`ragbits.insights.v1`, ADR 0287) as the console reads it: which features make
 * up the Insights area, the readiness block each module's describe answer carries, the state the
 * shell derives for a feature, and the Analytics drill-in link. Normative examples live in
 * `contract/insights/v1/` and are held to these types by `contract.test.ts`.
 *
 * Owned by the contract, not by any one page: a change here is a contract change.
 */
import type { Route } from '../routes'

export const INSIGHTS_CONTRACT = 'ragbits.insights.v1'

export type InsightsFeatureId = 'analytics' | 'evaluations' | 'annotations' | 'feedback' | 'simulations' | 'experiments'

/** What a module reports about itself in its describe answer's `insights` block. */
export type ModuleState = 'ready' | 'no_data' | 'unconfigured'

/**
 * What the shell shows for a feature. A module reports only a {@link ModuleState}; the rest are
 * derived (see {@link deriveFeatureState}). `enabled`: on, answering, but reporting no readiness
 * (a project older than this contract).
 */
export type FeatureState = ModuleState | 'enabled' | 'disabled' | 'unauthorized' | 'unavailable'

export const FEATURE_STATES: readonly FeatureState[] = ['ready', 'no_data', 'unconfigured', 'enabled', 'disabled', 'unauthorized', 'unavailable']

export type ReadinessCheck = { id: string; label: string; ok: boolean; detail?: string }

/** A console action that fixes what is missing; hidden from an operator without `permission`. */
export type NextAction = { label: string; route: Route; permission: string }

export type ModuleReadiness = {
    contract: typeof INSIGHTS_CONTRACT
    state: ModuleState
    summary: string
    checks: ReadinessCheck[]
    next_action: NextAction | null
}

export type InsightsFeature = {
    id: InsightsFeatureId
    label: string
    route: Route
    /** Any one of these extensions enabled makes the feature present. */
    extensions: readonly string[]
    /** The console permission that lets an operator see the feature's page. */
    permission: string
}

/**
 * The Insights area in navigation order. Analytics is the overview; Feedback lands on the existing
 * Reports page; Experiments keeps its own entry.
 */
export const INSIGHTS_FEATURES: readonly InsightsFeature[] = [
    { id: 'analytics', label: 'Analytics', route: 'analytics', extensions: ['analytics'], permission: 'admin:analytics:read' },
    { id: 'evaluations', label: 'Evaluations', route: 'evaluations', extensions: ['evaluations'], permission: 'admin:evaluations:read' },
    { id: 'annotations', label: 'Annotation dimensions', route: 'annotations', extensions: ['annotations'], permission: 'admin:annotations:read' },
    { id: 'feedback', label: 'Feedback', route: 'reports', extensions: ['feedback'], permission: 'admin:reports:read' },
    { id: 'simulations', label: 'Simulations', route: 'simulations', extensions: ['simulations'], permission: 'admin:simulations:read' },
    { id: 'experiments', label: 'Experiments', route: 'experiments', extensions: ['experiments'], permission: 'admin:experiments:read' },
]

/** What the shell knows when it derives a feature's state. */
export type FeatureObservation = {
    /** The enabled extensions the project announced, or `null` when it did not answer. */
    enabled: ReadonlySet<string> | null
    /** Whether the operator holds the feature's permission. */
    permitted: boolean
    /** The module's describe answer: a parsed readiness block, `'none'` when it answered without
     * one, `'failed'` when the call failed, `undefined` when it was not (or cannot be) asked. */
    readiness?: ModuleReadiness | 'none' | 'failed'
}

/**
 * disabled > unauthorized > unavailable > the module's own state. An unknown extension set (the
 * project is stopped or starting) is never read as disabled.
 */
export function deriveFeatureState(feature: InsightsFeature, seen: FeatureObservation): FeatureState {
    if (seen.enabled !== null && !feature.extensions.some((id) => seen.enabled!.has(id))) return 'disabled'
    if (!seen.permitted) return 'unauthorized'
    if (seen.enabled === null || seen.readiness === 'failed') return 'unavailable'
    if (seen.readiness === undefined || seen.readiness === 'none') return 'enabled'
    return seen.readiness.state
}

/** The `insights` block of a describe answer, or `null` when it is absent or not this contract. */
export function readinessOf(answer: unknown): ModuleReadiness | null {
    const block = (answer as { insights?: unknown } | null)?.insights as Partial<ModuleReadiness> | undefined
    if (!block || block.contract !== INSIGHTS_CONTRACT) return null
    if (block.state !== 'ready' && block.state !== 'no_data' && block.state !== 'unconfigured') return null
    if (typeof block.summary !== 'string' || !Array.isArray(block.checks)) return null
    return { contract: INSIGHTS_CONTRACT, state: block.state, summary: block.summary, checks: block.checks, next_action: block.next_action ?? null }
}

// --- Analytics drill-in ------------------------------------------------------------------------

export type LinkFilterOp = 'eq' | 'in' | 'gte' | 'lt'
export type LinkValue = string | number | boolean
export type LinkFilter = [column: string, op: LinkFilterOp, value: LinkValue | LinkValue[]]
export type AnalyticsLink = { dataset: string; filters: LinkFilter[] }

const ANALYTICS_PATH = '/admin/analytics'
/** A provided dataset id (`rb2.analytics.datasets.DATASET_ID`) or a native table name. */
const DATASET = /^(?:[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,2}|conversations|turns|annotations|subagents|subagent_runs|spend)$/
const COLUMN = /^[A-Za-z_][A-Za-z0-9_]{0,63}$/
const OPS: readonly LinkFilterOp[] = ['eq', 'in', 'gte', 'lt']
const MAX_FILTERS = 16

const scalar = (v: unknown): v is LinkValue => typeof v === 'string' || typeof v === 'boolean' || (typeof v === 'number' && Number.isFinite(v))

/** The `/admin/analytics?dataset=…&filter=…` address that opens Analytics on `link`. */
export function analyticsHref(link: AnalyticsLink): string {
    const query = new URLSearchParams({ dataset: link.dataset })
    for (const filter of link.filters) query.append('filter', JSON.stringify(filter))
    return `${ANALYTICS_PATH}?${query.toString().replace(/\+/g, '%20')}`
}

/**
 * The drill-in `search` names, or `null` when it names none (a plain `/admin/analytics`, which opens
 * the saved layout) or names it badly — a malformed link never half-applies.
 */
export function parseAnalyticsLink(search: string): AnalyticsLink | null {
    const query = new URLSearchParams(search)
    const dataset = query.get('dataset')
    if (dataset === null || !DATASET.test(dataset)) return null
    const raw = query.getAll('filter')
    if (raw.length > MAX_FILTERS) return null
    const filters: LinkFilter[] = []
    for (const text of raw) {
        let parsed: unknown
        try {
            parsed = JSON.parse(text)
        } catch {
            return null
        }
        if (!Array.isArray(parsed) || parsed.length !== 3) return null
        const [column, op, value] = parsed as [unknown, unknown, unknown]
        if (typeof column !== 'string' || !COLUMN.test(column) || !OPS.includes(op as LinkFilterOp)) return null
        const ok = op === 'in' ? Array.isArray(value) && value.length > 0 && value.length <= 100 && value.every(scalar) : scalar(value)
        if (!ok) return null
        filters.push([column, op as LinkFilterOp, value as LinkValue | LinkValue[]])
    }
    return { dataset, filters }
}

// --- quality datasets ----------------------------------------------------------------------------

/** The provided quality datasets and the default panel ids each must declare. */
export const QUALITY_DATASETS = {
    'evaluations.scores': ['mean-score-per-agent', 'score-trend', 'pass-rate', 'score-errors'],
    'evaluations.batch_scores': ['batch-mean-per-run', 'batch-pass-rate'],
    'feedback.conversation_ratings': ['rating-distribution', 'ratings-per-day'],
    'simulations.runs': ['outcomes-per-target', 'simulation-runs-per-day'],
} as const satisfies Record<string, readonly string[]>

export type QualityDatasetId = keyof typeof QUALITY_DATASETS
