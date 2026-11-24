/**
 * The Insights area as the shell presents it, held to the contract's fixtures (`readiness.json`,
 * `status.json`): which calls are made, which states come out, and what a restricted operator is
 * never offered.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Permissions } from '../permissions'
import { ADDRESS_EVENT, DRILL_IN_EVENT } from '../analytics/AnalyticsPage'
import { INSIGHTS_FEATURES, type FeatureState, type InsightsFeatureId, type ModuleReadiness } from './contract'
import { READINESS_FIXTURE, STATUS_FIXTURE } from './fixtures'
import { ANALYTICS_ADDRESS_EVENT, ANALYTICS_DRILL_IN_EVENT, followAnalyticsLink } from './navigation'
import {
    describeFilters,
    describeRequests,
    featureOfDataset,
    fetchDescribeAnswers,
    insightsNav,
    insightsStatus,
    tally,
    type DescribeAnswers,
    type InsightsContext,
} from './status'

vi.mock('../analytics/dashboard', () => ({ mountAnalytics: vi.fn(() => vi.fn()) }))

const grants = (...ids: string[]): Permissions => ({ allow: ids.map((permission) => ({ permission })), deny: [] })
const ADMIN = grants('admin:*')
const ALL = new Set(['analytics', 'evaluations', 'annotations', 'feedback', 'simulations', 'experiments'])
const ctx = (held: Permissions | undefined, enabled: ReadonlySet<string> | null = ALL): InsightsContext => ({ held, enabled })
const ok = (body: unknown) => ({ status: 200, body })
const block = (id: keyof typeof READINESS_FIXTURE.modules) => ({ insights: READINESS_FIXTURE.modules[id] })
const ratings = (enabled: number) => ok({ rows: [], metrics: { enabled, rated: 0 }, stats: {} })

/** Every module answering with its fixture readiness block. */
const FIXTURE_ANSWERS: DescribeAnswers = {
    analytics: ok({ datasets: [], ...block('analytics') }),
    evaluations: ok({ contract: 'ragbits.evaluations.v1', metrics: [], ...block('evaluations') }),
    annotations: ok(block('annotations')),
    simulations: ok(block('simulations')),
    feedback: ratings(0),
}

const byId = (statuses: ReturnType<typeof insightsStatus>) => Object.fromEntries(statuses.map((s) => [s.feature.id, s])) as Record<InsightsFeatureId, (typeof statuses)[number]>

describe('state derivation from the fixtures', () => {
    it('reports each module its own readiness state and summary', () => {
        const statuses = byId(insightsStatus(ctx(ADMIN), FIXTURE_ANSWERS))
        for (const id of ['analytics', 'evaluations', 'annotations', 'simulations'] as const) {
            const module = READINESS_FIXTURE.modules[id] as ModuleReadiness
            expect(statuses[id].state).toBe(module.state)
            expect(statuses[id].summary).toBe(module.summary)
            expect(statuses[id].checks).toEqual(module.checks)
        }
        expect(statuses.experiments.state).toBe('enabled')
    })

    it('derives the contract status.json view, feature by feature', () => {
        // status.json's world: experiments is off, the operator cannot read annotations, the
        // simulations describe call failed, and conversation stars are off.
        const enabled = new Set(['analytics', 'evaluations', 'annotations', 'feedback', 'simulations'])
        const held: Permissions = { allow: [{ permission: 'admin:*' }], deny: [{ permission: 'admin:annotations:read' }] }
        const answers: DescribeAnswers = { ...FIXTURE_ANSWERS, annotations: undefined, simulations: 'failed' }
        const statuses = insightsStatus(ctx(held, enabled), answers)
        expect(statuses.map((s) => s.feature.id)).toEqual(STATUS_FIXTURE.features.map((f) => f.id))
        for (const [status, expected] of statuses.map((s, i) => [s, STATUS_FIXTURE.features[i]] as const)) {
            expect(status.state, status.feature.id).toBe(expected.state as FeatureState)
            expect(status.summary, status.feature.id).toBe(expected.summary)
            expect(status.nextAction && { label: status.nextAction.label, route: status.nextAction.route, permission: status.nextAction.permission }, status.feature.id).toEqual(expected.next_action)
        }
    })

    it('is disabled > unauthorized > unavailable > the module state', () => {
        const statuses = byId(insightsStatus(ctx(grants('admin:analytics:read'), new Set(['analytics'])), { evaluations: 'failed' }))
        expect(statuses.evaluations.state).toBe('disabled')
        const unauthorized = byId(insightsStatus(ctx(grants('admin:analytics:read')), { evaluations: 'failed' }))
        expect(unauthorized.evaluations.state).toBe('unauthorized')
    })

    it('never reads an unknown extension set as disabled', () => {
        const statuses = insightsStatus(ctx(ADMIN, null), {})
        expect(statuses.every((s) => s.state === 'unavailable')).toBe(true)
        expect(statuses[0].guidance).toMatch(/stopped or starting/)
    })

    it.each([
        [{ status: 403, body: null }, 'unauthorized'],
        [{ status: 404, body: null }, 'enabled'],
        [{ status: 502, body: null }, 'unavailable'],
        ['failed' as const, 'unavailable'],
        [ok({ insights: { contract: 'ragbits.insights.v0', state: 'ready', summary: '', checks: [] } }), 'enabled'],
        [ok({ metrics: [] }), 'enabled'],
    ])('reads describe answer %j as %s', (answer, state) => {
        expect(byId(insightsStatus(ctx(ADMIN), { evaluations: answer })).evaluations.state).toBe(state)
    })

    it('a 403 from a withholding deployment says so rather than naming a permission held', () => {
        const status = byId(insightsStatus(ctx(ADMIN), { evaluations: { status: 403, body: null } })).evaluations
        expect(status.guidance).toMatch(/withhold conversation content/)
        expect(status.href).toBeNull()
    })

    it('tallies the overview', () => {
        expect(tally(insightsStatus(ctx(ADMIN), FIXTURE_ANSWERS))).toBe('2 ready · 1 needs setup · 1 no data yet · 2 on')
    })
})

describe('describe calls', () => {
    const urls = (c: InsightsContext) => describeRequests('shop', c).map((r) => `${r.method} ${r.url}`)

    it('asks every enabled module the operator may read, through the launcher relay', () => {
        expect(urls(ctx(ADMIN))).toEqual([
            'GET /api/agents/shop/analytics/datasets',
            'GET /api/agents/shop/evaluations',
            'GET /api/agents/shop/annotations/status',
            'GET /api/agents/shop/simulations',
            'POST /api/agents/shop/analytics/datasets/feedback.conversation_ratings/query',
        ])
        expect(describeRequests('shop', ctx(ADMIN)).at(-1)?.body).toBe('{"limit":1}')
    })

    it('makes no call the operator is not permitted to make', () => {
        expect(urls(ctx(grants('admin:analytics:read')))).toEqual(['GET /api/agents/shop/analytics/datasets'])
        // Evaluations read conversations: without (or withheld) conversation access, no call.
        expect(urls(ctx(grants('admin:evaluations:read')))).toEqual([])
        expect(urls(ctx(grants('admin:evaluations:read', 'admin:conversations:read')))).toEqual(['GET /api/agents/shop/evaluations'])
        // Ratings are read through Analytics: Reports access alone does not read them.
        expect(urls(ctx(grants('admin:reports:read')))).toEqual([])
    })

    it('asks nothing of a disabled module, nor of a project that did not answer', () => {
        expect(urls(ctx(ADMIN, new Set(['analytics'])))).toEqual(['GET /api/agents/shop/analytics/datasets'])
        expect(urls(ctx(ADMIN, null))).toEqual([])
        expect(urls(ctx(ADMIN))).not.toContain('GET /api/agents/shop/experiments')
    })

    it('keeps status for a call that never answered, and posts the ratings query', async () => {
        const fetchImpl = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
            if (String(url).endsWith('/simulations')) throw new TypeError('network down')
            if (init?.method === 'POST') return new Response(JSON.stringify({ metrics: { enabled: 1 } }), { status: 200 })
            return new Response('nope', { status: 503 })
        }) as unknown as typeof fetch
        const answers = await fetchDescribeAnswers(describeRequests('shop', ctx(ADMIN)), undefined, fetchImpl)
        expect(answers.simulations).toBe('failed')
        expect(answers.evaluations).toEqual({ status: 503, body: null })
        expect(answers.feedback).toEqual({ status: 200, body: { metrics: { enabled: 1 } } })
        expect(byId(insightsStatus(ctx(ADMIN), answers)).feedback.ratings).toBe('on')
    })
})

describe('next actions', () => {
    const evaluation = (held: Permissions, enabled: ReadonlySet<string> = ALL) => byId(insightsStatus(ctx(held, enabled), FIXTURE_ANSWERS)).evaluations

    it('is offered to an operator holding its permission, with its console address', () => {
        expect(evaluation(ADMIN).nextAction).toEqual({ label: 'Create an evaluation', route: 'evaluations', permission: 'admin:evaluations:manage', href: '/admin/evaluations' })
    })

    it('is hidden without it, and the words name who can act', () => {
        const status = evaluation(grants('admin:evaluations:read', 'admin:conversations:read'))
        expect(status.state).toBe('unconfigured')
        expect(status.nextAction).toBeNull()
        expect(status.guidance).toContain('“admin:evaluations:manage”')
    })

    it('is dropped when it names a route that does not exist or the project does not serve', () => {
        const strange = (route: string) => ok({ insights: { ...READINESS_FIXTURE.modules.evaluations, next_action: { label: 'Go', route, permission: 'admin:evaluations:manage' } } })
        expect(byId(insightsStatus(ctx(ADMIN), { evaluations: strange('javascript:alert(1)') })).evaluations.nextAction).toBeNull()
        expect(byId(insightsStatus(ctx(ADMIN, new Set(['evaluations'])), { evaluations: strange('simulations') })).evaluations.nextAction).toBeNull()
    })

    it('is never shown for a module the operator was refused', () => {
        const statuses = insightsStatus(ctx(grants('admin:analytics:read')), FIXTURE_ANSWERS)
        expect(statuses.filter((s) => s.nextAction)).toEqual([])
    })
})

describe('restricted operators', () => {
    it('analytics-only access opens Analytics and nothing else', () => {
        const analyst = ctx(grants('admin:analytics:read'))
        expect(insightsNav(analyst).map((item) => item.route)).toEqual(['analytics'])
        const statuses = byId(insightsStatus(analyst, FIXTURE_ANSWERS))
        expect(statuses.analytics.href).toBe('/admin/analytics')
        for (const id of ['evaluations', 'annotations', 'feedback', 'simulations', 'experiments'] as const) {
            expect(statuses[id].state).toBe('unauthorized')
            expect(statuses[id].href).toBeNull()
            expect(statuses[id].nextAction).toBeNull()
            // A module's own words reach only an operator it would have answered.
            expect(statuses[id].summary).toBeNull()
            expect(statuses[id].checks).toEqual([])
        }
        // Its quality signals are analytics data, and open in Analytics.
        expect(statuses.evaluations.signals.map((s) => s.href)).toContain('/admin/analytics?dataset=evaluations.scores')
    })

    it('without Analytics there is no link into it', () => {
        const statuses = insightsStatus(ctx(grants('admin:evaluations:read', 'admin:conversations:read', 'admin:simulations:read')), FIXTURE_ANSWERS)
        expect(statuses.flatMap((s) => s.signals)).toEqual([])
    })
})

describe('the Insights nav group', () => {
    it('lists the features in contract order, Analytics first, Experiments kept', () => {
        expect(insightsNav(ctx(ADMIN)).map((item) => item.label)).toEqual(['Analytics', 'Evaluations', 'Annotation dimensions', 'Feedback', 'Simulations', 'Experiments'])
        expect(INSIGHTS_FEATURES[0].id).toBe('analytics')
    })

    it.each([
        [['admin:reports:read'], ['reports']],
        [['admin:annotations:read', 'admin:experiments:read'], ['annotations', 'experiments']],
        [['admin:simulations:read', 'admin:simulations:run'], ['simulations']],
        [['admin:evaluations:*'], []],
        [['admin:evaluations:*', 'admin:conversations:read'], ['evaluations']],
    ])('with %j offers %j', (held, routes) => {
        expect(insightsNav(ctx(grants(...held))).map((item) => item.route)).toEqual(routes)
    })

    it('hides a page whose extension is off, and keeps every page while the set is unknown', () => {
        expect(insightsNav(ctx(ADMIN, new Set(['analytics', 'simulations']))).map((item) => item.route)).toEqual(['analytics', 'simulations'])
        expect(insightsNav(ctx(ADMIN, null))).toHaveLength(INSIGHTS_FEATURES.length)
    })

    it('keeps the Reports page for bug reports alone, under its own name', () => {
        const items = insightsNav(ctx(ADMIN, new Set(['bugreports'])))
        expect(items.map((item) => [item.route, item.label])).toEqual([['reports', 'Reports']])
        expect(byId(insightsStatus(ctx(ADMIN, new Set(['bugreports'])), {})).feedback.state).toBe('disabled')
    })
})

describe('feedback status', () => {
    it.each([
        [ratings(1), 'Message thumbs on; conversation stars on'],
        [ratings(0), 'Message thumbs on; conversation stars off'],
        [{ status: 404, body: null }, 'Message thumbs on; conversation stars unknown'],
    ])('reads the ratings metric %j', (answer, summary) => {
        const status = byId(insightsStatus(ctx(ADMIN), { feedback: answer })).feedback
        expect(status.state).toBe('enabled')
        expect(status.summary).toBe(summary)
    })

    it('says where stars are turned on, and offers no link into ratings that are off', () => {
        const status = byId(insightsStatus(ctx(ADMIN), { feedback: ratings(0) })).feedback
        expect(status.guidance).toContain('feedback(conversation_rating=True)')
        expect(status.signals).toEqual([])
        expect(byId(insightsStatus(ctx(ADMIN), { feedback: ratings(1) })).feedback.signals.map((s) => s.label)).toEqual(['Conversation ratings', 'Low ratings (0–2)'])
    })

    it('a refused ratings read does not make Feedback unauthorized', () => {
        expect(byId(insightsStatus(ctx(ADMIN), { feedback: { status: 403, body: null } })).feedback.state).toBe('enabled')
    })
})

describe('drill-through', () => {
    it('leads a dataset back to the page that owns it', () => {
        expect(featureOfDataset('evaluations.batch_scores')?.route).toBe('evaluations')
        expect(featureOfDataset('feedback.conversation_ratings')?.route).toBe('reports')
        expect(featureOfDataset('simulations.runs')?.route).toBe('simulations')
        expect(featureOfDataset('annotations')?.route).toBe('annotations')
        expect(featureOfDataset('turns')).toBeUndefined()
    })

    it('says a drill-in filter in words', () => {
        expect(describeFilters({ dataset: 'feedback.conversation_ratings', filters: [['rating', 'gte', 3], ['role', 'in', ['main', 'additional']]] })).toBe('rating ≥ 3 · role in main, additional')
    })

    describe('following a link in place', () => {
        afterEach(() => window.history.replaceState(null, '', '/'))

        it('keeps the query, shows Analytics and tells an open page to reread the address', () => {
            const show = vi.fn()
            const heard = vi.fn()
            document.addEventListener(DRILL_IN_EVENT, heard)
            const event = { preventDefault: vi.fn(), metaKey: false, ctrlKey: false, shiftKey: false, button: 0 }
            expect(followAnalyticsLink('/admin/analytics?dataset=simulations.runs', show, event)).toBe(true)
            document.removeEventListener(DRILL_IN_EVENT, heard)
            expect(location.pathname + location.search).toBe('/admin/analytics?dataset=simulations.runs')
            expect(event.preventDefault).toHaveBeenCalled()
            expect(show).toHaveBeenCalled()
            expect(heard).toHaveBeenCalledTimes(1)
            expect(ANALYTICS_DRILL_IN_EVENT).toBe(DRILL_IN_EVENT)
            expect(ANALYTICS_ADDRESS_EVENT).toBe(ADDRESS_EVENT)
        })

        it('leaves a modified click to the browser', () => {
            const show = vi.fn()
            const event = { preventDefault: vi.fn(), metaKey: true, ctrlKey: false, shiftKey: false, button: 0 }
            expect(followAnalyticsLink('/admin/analytics?dataset=simulations.runs', show, event)).toBe(false)
            expect(event.preventDefault).not.toHaveBeenCalled()
            expect(show).not.toHaveBeenCalled()
        })
    })
})
