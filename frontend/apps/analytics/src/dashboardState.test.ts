import { describe, expect, it } from 'vitest'

import { assertCurrentAnalyticsPayload, LoadCoordinator, parseSavedLayout } from './dashboardState'

describe('saved dashboard layouts', () => {
    it('accepts panel configs', () => {
        expect(parseSavedLayout('{"spend":{"plugin":"Y Bar"}}')).toEqual({
            version: 1,
            configs: { spend: { plugin: 'Y Bar' } },
        })
    })

    it('accepts a draggable dashboard layout', () => {
        expect(
            parseSavedLayout(
                '{"version":2,"panels":[{"id":"spend","title":"spend","table":"conversations","config":{"plugin":"Y Bar"},"x":0,"y":1,"w":6,"h":5}]}'
            )
        ).toEqual({
            version: 2,
            panels: [
                {
                    id: 'spend',
                    title: 'spend',
                    table: 'conversations',
                    config: { plugin: 'Y Bar' },
                    x: 0,
                    y: 1,
                    w: 6,
                    h: 5,
                },
            ],
        })
    })

    it.each(['null', '[]', '{"spend":null}', '{"spend":[]}'])('rejects invalid shape %s', (raw) => {
        expect(parseSavedLayout(raw)).toBeNull()
    })

    it.each([
        '{"version":2,"panels":[{"id":"x","title":"x","table":"unknown","config":{}}]}',
        '{"version":2,"panels":[{"id":"x","title":"x","table":"turns","config":{},"w":0}]}',
        '{"version":2,"panels":[{"id":"x","title":"x","table":"turns","config":{}},{"id":"x","title":"again","table":"turns","config":{}}]}',
    ])('rejects an invalid draggable layout %s', (raw) => {
        expect(parseSavedLayout(raw)).toBeNull()
    })
})

describe('dashboard loads', () => {
    it('rejects the previous analytics payload with a restart instruction', () => {
        expect(() =>
            assertCurrentAnalyticsPayload({
                scope: { tenant_id: 'tenant' },
                stats: {},
                dimensions: [],
                label_columns: [],
                conversations: [],
                annotations: [],
            })
        ).toThrow('restart the project')
    })

    it('accepts the current four-table payload', () => {
        expect(() =>
            assertCurrentAnalyticsPayload({
                stats: {},
                totals: {},
                dimensions: [],
                label_columns: [],
                conversations: [],
                turns: [],
                annotations: [],
                subagents: [],
            })
        ).not.toThrow()
    })

    it('aborts and invalidates the previous load', () => {
        const coordinator = new LoadCoordinator()
        const first = coordinator.begin()
        const second = coordinator.begin()

        expect(first.signal.aborted).toBe(true)
        expect(coordinator.isCurrent(first)).toBe(false)
        expect(coordinator.isCurrent(second)).toBe(true)
    })
})
