import { describe, expect, it } from 'vitest'
import { ROUTE_PATHS, type Route } from '../routes'
import {
    FEATURE_STATES,
    INSIGHTS_FEATURES,
    QUALITY_DATASETS,
    analyticsHref,
    deriveFeatureState,
    parseAnalyticsLink,
    readinessOf,
    type AnalyticsLink,
} from './contract'
import { DATASET_FIXTURES, LINKS_FIXTURE, READINESS_FIXTURE, STATUS_FIXTURE } from './fixtures'

describe('Insights contract', () => {
    it('names features by real console routes, in the fixture order', () => {
        for (const feature of INSIGHTS_FEATURES) expect(ROUTE_PATHS[feature.route as Route]).toBeDefined()
        expect(STATUS_FIXTURE.features.map((f) => f.id)).toEqual(INSIGHTS_FEATURES.map((f) => f.id))
        for (const entry of STATUS_FIXTURE.features) {
            const feature = INSIGHTS_FEATURES.find((f) => f.id === entry.id)!
            expect(entry.route).toBe(feature.route)
            expect(entry.permission).toBe(feature.permission)
            expect(entry.extensions).toEqual(feature.extensions)
        }
        expect(STATUS_FIXTURE.states).toEqual(FEATURE_STATES)
    })

    it('reads every module readiness fixture and refuses a foreign block', () => {
        for (const block of Object.values(READINESS_FIXTURE.modules)) {
            const parsed = readinessOf({ insights: block })
            expect(parsed?.state).toBe(block.state)
            if (parsed?.next_action) expect(ROUTE_PATHS[parsed.next_action.route]).toBeDefined()
        }
        expect(readinessOf({})).toBeNull()
        expect(readinessOf({ insights: { contract: 'other', state: 'ready', summary: '', checks: [] } })).toBeNull()
        expect(readinessOf({ insights: { contract: 'ragbits.insights.v1', state: 'disabled', summary: '', checks: [] } })).toBeNull()
    })

    it('derives disabled before unauthorized before unavailable before the module state', () => {
        const evaluations = INSIGHTS_FEATURES.find((f) => f.id === 'evaluations')!
        const block = readinessOf({ insights: READINESS_FIXTURE.modules.evaluations })!
        const on = new Set(['evaluations'])
        expect(deriveFeatureState(evaluations, { enabled: new Set(), permitted: false, readiness: 'failed' })).toBe('disabled')
        expect(deriveFeatureState(evaluations, { enabled: on, permitted: false, readiness: block })).toBe('unauthorized')
        expect(deriveFeatureState(evaluations, { enabled: on, permitted: true, readiness: 'failed' })).toBe('unavailable')
        expect(deriveFeatureState(evaluations, { enabled: null, permitted: true })).toBe('unavailable')
        expect(deriveFeatureState(evaluations, { enabled: on, permitted: true, readiness: 'none' })).toBe('enabled')
        expect(deriveFeatureState(evaluations, { enabled: on, permitted: true, readiness: block })).toBe('unconfigured')
    })

    it('round-trips every link example and rejects the malformed ones', () => {
        for (const example of LINKS_FIXTURE.examples) {
            const link = example.link as AnalyticsLink
            expect(analyticsHref(link)).toBe(example.href)
            expect(parseAnalyticsLink(new URL(example.href, 'https://x').search)).toEqual(link)
        }
        for (const href of LINKS_FIXTURE.rejected) expect(parseAnalyticsLink(new URL(href, 'https://x').search)).toBeNull()
        expect(parseAnalyticsLink('')).toBeNull()
    })

    it('lists the panel ids each quality dataset fixture declares', () => {
        for (const [id, panels] of Object.entries(QUALITY_DATASETS)) {
            const fixture = DATASET_FIXTURES[id as keyof typeof DATASET_FIXTURES]
            expect(fixture.dataset).toBe(id)
            expect(fixture.panels).toEqual(panels)
        }
    })
})
