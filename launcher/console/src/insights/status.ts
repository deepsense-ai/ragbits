/**
 * The Insights area as the shell presents it (contract §4–§5, ADR 0287): which features an operator
 * may open, which describe calls the shell makes for them, the state and the actionable words each
 * feature gets, and the links from a quality signal to the page that owns it.
 *
 * Pure, so the rules are tests rather than hopes:
 *
 * - **A describe call the operator may not make is not made.** A feature whose read permission the
 *   operator lacks is `unauthorized` without a request; one whose extension is off is `disabled`
 *   without a request; and nothing is asked of a project that did not say what it has on.
 * - **A `next_action` is offered only to an operator holding its `permission`**, and only for a
 *   console route the project serves. Without it, the words name who can act instead.
 * - **Analytics-only access grants nothing else.** A feature card links to its page only when the
 *   operator may open that page; links into Analytics are analytics data, gated on reading it.
 * - **Application configuration is read, never kept.** What is off in the application is said to be
 *   changed in the application; the console stores no copy of it (contract §1).
 */
import { datasetQueryPath, datasetsPath } from '../launcherAnalytics'
import * as perm from '../permissions'
import { allows, type Permissions } from '../permissions'
import { BASE, ROUTE_PATHS, routeAvailable, type Route } from '../routes'
import {
    INSIGHTS_FEATURES,
    analyticsHref,
    deriveFeatureState,
    readinessOf,
    type AnalyticsLink,
    type FeatureObservation,
    type FeatureState,
    type InsightsFeature,
    type InsightsFeatureId,
    type LinkFilter,
    type ModuleReadiness,
    type NextAction,
    type ReadinessCheck,
} from './contract'

/** What the shell knows about the project and the operator when it presents the Insights area. */
export interface InsightsContext {
    /** The extensions the project announced as on, or `null` when it did not answer. */
    enabled: ReadonlySet<string> | null
    /** The operator's resolved permissions (`/api/me`), conversation withholding already applied. */
    held: Permissions | undefined
}

export const ANALYTICS_READ = 'admin:analytics:read'

/**
 * Every permission the launcher checks before it relays a feature's page reads — the feature's own
 * (contract `permission`) and any the launcher adds. Evaluations read conversation content, so the
 * launcher also wants `admin:conversations:read`, which a deployment that withholds conversations
 * takes from everybody.
 */
export const FEATURE_ACCESS: Record<InsightsFeatureId, readonly string[]> = {
    analytics: [ANALYTICS_READ],
    evaluations: [perm.EVALUATIONS_READ, perm.CONVERSATIONS_READ],
    annotations: [perm.ANNOTATIONS_READ],
    feedback: [perm.REPORTS_READ],
    simulations: [perm.SIMULATIONS_READ],
    experiments: [perm.EXPERIMENTS_READ],
}

/** The Insights routes, in navigation order. */
export const INSIGHTS_ROUTES: readonly Route[] = INSIGHTS_FEATURES.map((feature) => feature.route)

export const featureOf = (route: Route): InsightsFeature | undefined => INSIGHTS_FEATURES.find((feature) => feature.route === route)

export const featureById = (id: InsightsFeatureId): InsightsFeature => INSIGHTS_FEATURES.find((feature) => feature.id === id)!

/** The permissions in `FEATURE_ACCESS[feature]` the operator does not hold. */
export const missingAccess = (feature: InsightsFeature, held: Permissions | undefined): string[] =>
    FEATURE_ACCESS[feature.id].filter((permission) => !allows(held, permission))

/** Whether the operator may open the feature's page (and make its describe call). */
export const mayOpen = (feature: InsightsFeature, held: Permissions | undefined): boolean => missingAccess(feature, held).length === 0

const extensionOn = (feature: InsightsFeature, enabled: ReadonlySet<string> | null): boolean =>
    enabled !== null && feature.extensions.some((id) => enabled.has(id))

/**
 * The page a feature's nav entry opens. Feedback lands on Reports, which also serves bug reports:
 * with only `bugreports` on it is still offered, as Reports.
 */
export function navLabel(feature: InsightsFeature, enabled: ReadonlySet<string> | null): string {
    if (feature.id === 'feedback' && enabled !== null && !enabled.has('feedback')) return 'Reports'
    return feature.label
}

export interface InsightsNavItem {
    feature: InsightsFeature
    route: Route
    label: string
}

/**
 * The Insights nav group: every feature the operator may open whose page the project serves (or
 * might — an unknown extension set hides nothing).
 */
export function insightsNav(ctx: InsightsContext): InsightsNavItem[] {
    return INSIGHTS_FEATURES.filter((feature) => mayOpen(feature, ctx.held) && routeAvailable(feature.route, ctx.enabled)).map((feature) => ({
        feature,
        route: feature.route,
        label: navLabel(feature, ctx.enabled),
    }))
}

// --- describe calls --------------------------------------------------------------------------------

const agentPath = (project: string, tail: string) => `/api/agents/${encodeURIComponent(project)}/${tail}`

/** Each module's describe answer, through the launcher's relay (contract `readiness.json` sources). */
const DESCRIBE: Partial<Record<InsightsFeatureId, (project: string) => string>> = {
    analytics: datasetsPath,
    evaluations: (project) => agentPath(project, 'evaluations'),
    annotations: (project) => agentPath(project, 'annotations/status'),
    simulations: (project) => agentPath(project, 'simulations'),
}

export const RATINGS_DATASET = 'feedback.conversation_ratings'

export interface DescribeRequest {
    feature: InsightsFeatureId
    url: string
    method: 'GET' | 'POST'
    body?: string
}

/**
 * The calls the shell makes for one status read. Feedback has no describe answer: whether
 * conversation ratings are on is the `enabled` metric of the ratings dataset, read with a one-row
 * query — and only by an operator who may read both Feedback and Analytics.
 */
export function describeRequests(project: string, ctx: InsightsContext): DescribeRequest[] {
    if (!project || ctx.enabled === null) return []
    const requests: DescribeRequest[] = []
    for (const feature of INSIGHTS_FEATURES) {
        if (!extensionOn(feature, ctx.enabled) || !mayOpen(feature, ctx.held)) continue
        const path = DESCRIBE[feature.id]
        if (path) requests.push({ feature: feature.id, url: path(project), method: 'GET' })
    }
    const feedback = featureById('feedback')
    if (ratingsReadable(ctx) && extensionOn(feedback, ctx.enabled) && mayOpen(feedback, ctx.held)) {
        requests.push({ feature: 'feedback', url: datasetQueryPath(project, RATINGS_DATASET), method: 'POST', body: JSON.stringify({ limit: 1 }) })
    }
    return requests
}

const ratingsReadable = (ctx: InsightsContext) => analyticsReadable(ctx)

/** Whether links into Analytics lead anywhere for this operator. */
export const analyticsReadable = (ctx: InsightsContext): boolean =>
    allows(ctx.held, ANALYTICS_READ) && ctx.enabled !== null && ctx.enabled.has('analytics')

/** One call's outcome: the status and parsed body, or `'failed'` when no answer came back. */
export type DescribeAnswer = { status: number; body: unknown } | 'failed'
export type DescribeAnswers = Partial<Record<InsightsFeatureId, DescribeAnswer>>

/** Make the calls `requests` names; a call that throws (other than an abort) is `'failed'`. */
export async function fetchDescribeAnswers(requests: readonly DescribeRequest[], signal?: AbortSignal, fetchImpl: typeof fetch = fetch): Promise<DescribeAnswers> {
    const settled = await Promise.all(
        requests.map(async (request): Promise<[InsightsFeatureId, DescribeAnswer]> => {
            try {
                const response = await fetchImpl(request.url, {
                    method: request.method,
                    signal,
                    credentials: 'same-origin',
                    headers: request.body ? { 'content-type': 'application/json' } : undefined,
                    body: request.body,
                })
                const body: unknown = response.ok ? await response.json().catch(() => null) : null
                return [request.feature, { status: response.status, body }]
            } catch (cause) {
                if (signal?.aborted) throw cause
                return [request.feature, 'failed']
            }
        }),
    )
    return Object.fromEntries(settled) as DescribeAnswers
}

// --- states --------------------------------------------------------------------------------------

/** What a describe answer tells `deriveFeatureState`. */
function observation(feature: InsightsFeature, ctx: InsightsContext, answer: DescribeAnswer | undefined): FeatureObservation {
    // Feedback's state is derived from the extension alone: its ratings read is Analytics' and only
    // adds words, so its refusal says nothing about Feedback.
    if (feature.id === 'feedback') return { enabled: ctx.enabled, permitted: mayOpen(feature, ctx.held) }
    const permitted = mayOpen(feature, ctx.held) && !(answer !== undefined && answer !== 'failed' && answer.status === 403)
    if (answer === undefined) return { enabled: ctx.enabled, permitted }
    if (answer === 'failed') return { enabled: ctx.enabled, permitted, readiness: 'failed' }
    // A module older than its describe route answers 404: it is on, and says nothing about itself.
    if (answer.status === 404) return { enabled: ctx.enabled, permitted, readiness: 'none' }
    if (answer.status < 200 || answer.status >= 300) return { enabled: ctx.enabled, permitted, readiness: 'failed' }
    return { enabled: ctx.enabled, permitted, readiness: readinessOf(answer.body) ?? 'none' }
}

export interface DrillLink {
    label: string
    link: AnalyticsLink
    href: string
}

const drill = (label: string, dataset: string, filters: LinkFilter[] = []): DrillLink => ({
    label,
    link: { dataset, filters },
    href: analyticsHref({ dataset, filters }),
})

/** Where a feature's quality signals open in Analytics. */
const SIGNALS: Partial<Record<InsightsFeatureId, DrillLink[]>> = {
    evaluations: [
        drill('Online scores', 'evaluations.scores'),
        drill('Errored checks', 'evaluations.scores', [['status', 'eq', 'error']]),
        drill('Batch scores', 'evaluations.batch_scores'),
    ],
    annotations: [drill('Labels carried now', 'annotations', [['role', 'in', ['main', 'additional']]])],
    feedback: [drill('Conversation ratings', RATINGS_DATASET), drill('Low ratings (0–2)', RATINGS_DATASET, [['rating', 'lt', 3]])],
    simulations: [drill('Simulation runs', 'simulations.runs'), drill('Errored runs', 'simulations.runs', [['outcome', 'eq', 'error']])],
}

/** Which feature owns a dataset an Analytics drill-in opened on — the page a signal leads back to. */
export function featureOfDataset(dataset: string): InsightsFeature | undefined {
    if (dataset.startsWith('evaluations.')) return featureById('evaluations')
    if (dataset.startsWith('feedback.')) return featureById('feedback')
    if (dataset.startsWith('simulations.')) return featureById('simulations')
    if (dataset === 'annotations') return featureById('annotations')
    return undefined
}

export type RatingsState = 'on' | 'off' | 'unknown'

export interface FeatureStatus {
    feature: InsightsFeature
    label: string
    state: FeatureState
    /** The module's own one-line summary, or the shell's for a derived feature; `null` when unknown. */
    summary: string | null
    /** What the state means and what to do about it, in words an operator can act on. */
    guidance: string
    checks: ReadinessCheck[]
    /** The module's next action, only when the operator holds its permission and the route is served. */
    nextAction: (NextAction & { href: string }) | null
    /** The feature's page, only when the operator may open it and the project serves it. */
    href: string | null
    /** The feature's quality signals in Analytics, only for an operator who reads Analytics. */
    signals: DrillLink[]
    /** Feedback only: whether conversation ratings are offered. */
    ratings?: RatingsState
}

export const routeHref = (route: Route): string => `${BASE}${ROUTE_PATHS[route]}`

const isRoute = (value: unknown): value is Route => typeof value === 'string' && Object.prototype.hasOwnProperty.call(ROUTE_PATHS, value)

/** A module's `next_action`, when this operator may take it here. */
function gatedAction(action: NextAction | null | undefined, ctx: InsightsContext): FeatureStatus['nextAction'] {
    if (!action || typeof action.permission !== 'string' || typeof action.label !== 'string' || !isRoute(action.route)) return null
    if (!allows(ctx.held, action.permission)) return null
    if (!routeAvailable(action.route, ctx.enabled)) return null
    return { ...action, href: routeHref(action.route) }
}

function ratingsOf(answer: DescribeAnswer | undefined): RatingsState {
    if (!answer || answer === 'failed' || answer.status !== 200) return 'unknown'
    const enabled = (answer.body as { metrics?: Record<string, unknown> } | null)?.metrics?.enabled
    return enabled === 1 ? 'on' : enabled === 0 ? 'off' : 'unknown'
}

const RATINGS_SUMMARY: Record<RatingsState, string> = {
    on: 'Message thumbs on; conversation stars on',
    off: 'Message thumbs on; conversation stars off',
    unknown: 'Message thumbs on; conversation stars unknown',
}

function ratingsGuidance(ratings: RatingsState, ctx: InsightsContext): string {
    if (ratings === 'off') return 'Conversation stars (0–5) are off. They are turned on in the application — feedback(conversation_rating=True) — not in the console.'
    if (ratings === 'on') return 'Users can thumb messages and rate whole conversations 0–5. Reports lists what they filed.'
    return analyticsReadable(ctx)
        ? 'Users can thumb messages. Whether conversation stars are on could not be read from Analytics.'
        : 'Users can thumb messages. Whether conversation stars are on is read through Analytics, which your role does not include.'
}

const permissionList = (permissions: readonly string[]) => permissions.map((permission) => `“${permission}”`).join(' and ')

function guidanceFor(feature: InsightsFeature, label: string, state: FeatureState, ctx: InsightsContext, readiness: ModuleReadiness | null, action: FeatureStatus['nextAction']): string {
    switch (state) {
        case 'disabled':
            return `${label} is not on in this application. It is added in the application's configuration (the ${feature.extensions.join(' / ')} extension in app.configure([...])) or switched on by its feature flag on the Plugins page.`
        case 'unauthorized': {
            const missing = missingAccess(feature, ctx.held)
            return missing.length
                ? `Your console role does not include ${permissionList(missing)}. Ask a console administrator for access.`
                : `The launcher refused this read — this deployment may withhold conversation content. Ask a console administrator.`
        }
        case 'unavailable':
            return ctx.enabled === null
                ? 'The project is stopped or starting, so what it has on is unknown. Start it from the Overview page.'
                : `${label} did not answer its status read. Refresh, or check the project's logs.`
        case 'unconfigured':
        case 'no_data': {
            const words = state === 'unconfigured' ? 'Needs setup.' : 'Set up; nothing recorded yet.'
            const wanted = readiness?.next_action
            if (action) return `${words} ${action.label} to get started.`
            if (wanted) return `${words} An operator holding “${wanted.permission}” can ${wanted.label.charAt(0).toLowerCase()}${wanted.label.slice(1)}.`
            return words
        }
        case 'ready':
            return 'Set up and recording.'
        case 'enabled':
            return 'On. This module reports no setup status.'
    }
}

/** One status per Insights feature, in navigation order (contract `status.json`). */
export function insightsStatus(ctx: InsightsContext, answers: DescribeAnswers): FeatureStatus[] {
    return INSIGHTS_FEATURES.map((feature): FeatureStatus => {
        const answer = answers[feature.id]
        const seen = observation(feature, ctx, answer)
        const state = deriveFeatureState(feature, seen)
        const label = navLabel(feature, ctx.enabled)
        const readiness = typeof seen.readiness === 'object' ? seen.readiness : null
        // A module's words are shown only to an operator it answered.
        const visible = state !== 'disabled' && state !== 'unauthorized' && state !== 'unavailable'
        const action = visible ? gatedAction(readiness?.next_action, ctx) : null
        const ratings = feature.id === 'feedback' ? ratingsOf(answer) : undefined
        let summary = visible ? readiness?.summary ?? null : null
        let guidance = guidanceFor(feature, label, state, ctx, readiness, action)
        if (feature.id === 'feedback' && visible) {
            summary = RATINGS_SUMMARY[ratings!]
            guidance = ratingsGuidance(ratings!, ctx)
        }
        const signals =
            analyticsReadable(ctx) && extensionOn(feature, ctx.enabled) ? (SIGNALS[feature.id] ?? []).filter((signal) => !(feature.id === 'feedback' && ratings === 'off' && signal.link.dataset === RATINGS_DATASET)) : []
        return {
            feature,
            label,
            state,
            summary,
            guidance,
            checks: visible ? readiness?.checks ?? [] : [],
            nextAction: action,
            href: mayOpen(feature, ctx.held) && state !== 'disabled' && state !== 'unauthorized' && routeAvailable(feature.route, ctx.enabled) ? routeHref(feature.route) : null,
            signals,
            ratings,
        }
    })
}

/** How a state reads on a badge. */
export const STATE_LABEL: Record<FeatureState, string> = {
    ready: 'Ready',
    no_data: 'No data yet',
    unconfigured: 'Needs setup',
    enabled: 'On',
    disabled: 'Not enabled',
    unauthorized: 'No access',
    unavailable: 'Unavailable',
}

/** A tally for the overview's one-line summary, e.g. "3 ready · 1 needs setup · 1 not enabled". */
export function tally(statuses: readonly FeatureStatus[]): string {
    const counts = new Map<FeatureState, number>()
    for (const status of statuses) counts.set(status.state, (counts.get(status.state) ?? 0) + 1)
    return [...counts.entries()].map(([state, n]) => `${n} ${STATE_LABEL[state].toLowerCase()}`).join(' · ')
}

/** Whether the overview should open its setup panel: something needs the operator's attention. */
export const needsAttention = (statuses: readonly FeatureStatus[]): boolean =>
    statuses.some((status) => status.state === 'unconfigured' || status.state === 'no_data' || status.state === 'unavailable')

// --- filter context ------------------------------------------------------------------------------

const OP_WORDS: Record<LinkFilter[1], string> = { eq: '=', in: 'in', gte: '≥', lt: '<' }

/** A drill-in's filters as words: `rating ≥ 3 · agent = support`. */
export function describeFilters(link: AnalyticsLink): string {
    return link.filters
        .map(([column, op, value]) => `${column} ${OP_WORDS[op]} ${Array.isArray(value) ? value.map(String).join(', ') : String(value)}`)
        .join(' · ')
}
