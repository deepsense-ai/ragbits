import { describe, expect, it } from 'vitest'

import {
    assertCurrentAnalyticsPayload,
    availableLayoutSources,
    describeProvenance,
    effectiveLayoutSource,
    layoutBadge,
    layoutForSource,
    LoadCoordinator,
    parseLayoutSource,
    parseLayoutValue,
    partitionPanels,
    withDormant,
    resolveLayout,
    type ParsedSavedLayout,
} from './dashboardState'

describe('saved dashboard layouts', () => {
    const readFixture = (json: string) => parseLayoutValue(JSON.parse(json))

    it('accepts panel configs', () => {
        expect(readFixture('{"spend":{"plugin":"Y Bar"}}')).toEqual({
            version: 1,
            configs: { spend: { plugin: 'Y Bar' } },
        })
    })

    it('accepts a draggable dashboard layout', () => {
        expect(
            readFixture(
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
        expect(readFixture(raw)).toBeNull()
    })

    it('accepts a panel on an application dataset, by its namespaced id', () => {
        const layout = readFixture('{"version":2,"panels":[{"id":"shop.orders/revenue","title":"Revenue","table":"shop.orders","config":{}}]}')
        expect(layout?.version === 2 && layout.panels[0].table).toBe('shop.orders')
    })

    it('accepts native and unknown table keys so unavailable panels can stay dormant', () => {
        for (const table of ['conversations', 'turns', 'annotations', 'subagents', 'business_turns', 'business_llm_calls', 'unknown']) {
            expect(readFixture(`{"version":2,"panels":[{"id":"x","title":"x","table":"${table}","config":{}}]}`)).not.toBeNull()
        }
    })

    it.each([
        '{"version":2,"panels":[{"id":"x","title":"x","table":"","config":{}}]}',
        '{"version":2,"panels":[{"id":"x","title":"x","table":"Shop.Orders","config":{}}]}',
        '{"version":2,"panels":[{"id":"x","title":"x","table":"../facts","config":{}}]}',
        '{"version":2,"panels":[{"id":"x","title":"x","table":"turns","config":{},"w":0}]}',
        '{"version":2,"panels":[{"id":"x","title":"x","table":"turns","config":{}},{"id":"x","title":"again","table":"turns","config":{}}]}',
    ])('rejects an invalid draggable layout %s', (raw) => {
        expect(readFixture(raw)).toBeNull()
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

describe('layout precedence', () => {
    const layout = (id: string): ParsedSavedLayout => ({
        version: 2,
        panels: [{ id, title: id, table: 'conversations', config: {} }],
    })

    it("prefers this operator's own layout over everything else", () => {
        expect(
            resolveLayout({ personal: layout('mine'), main: layout('project') })
        ).toEqual({ layout: layout('mine'), source: 'personal' })
    })

    it('falls back to the project layout for an operator who saved nothing', () => {
        expect(resolveLayout({ personal: null, main: layout('project') })).toEqual({
            layout: layout('project'),
            source: 'main',
        })
    })

    it('resolves to no layout at all, leaving the shipped panels to the caller', () => {
        expect(resolveLayout({ personal: null, main: null })).toEqual({
            layout: null,
            source: 'shipped',
        })
    })

    it('validates a layout that arrived from the launcher rather than trusting it', () => {
        expect(parseLayoutValue(layout('stored'))).toEqual(layout('stored'))
        expect(parseLayoutValue({ version: 2, panels: [{ id: 'no title' }] })).toBeNull()
        expect(parseLayoutValue(null)).toBeNull()
    })
})

describe('what the layout badge reports', () => {
    const layout = (id: string): ParsedSavedLayout => ({
        version: 2,
        panels: [{ id, title: id, table: 'conversations', config: {} }],
    })
    const nothing = { personal: null, main: null }
    const unheld = { personal: false, main: false }

    it('names the candidate that won', () => {
        expect(layoutBadge('personal', { personal: layout('mine'), main: null }, { personal: true, main: false }, true)).toBe(
            'personal'
        )
        expect(layoutBadge('shipped', nothing, unheld, true)).toBe('shipped')
    })

    it('separates a store it could not reach from having nothing saved', () => {
        expect(layoutBadge('shipped', nothing, unheld, false)).toBe('unavailable')
    })

    it('says a stored layout is unreadable rather than pretending nothing was saved', () => {
        // The launcher holds a personal layout, but it did not parse — so resolution fell past it.
        expect(layoutBadge('shipped', nothing, { personal: true, main: false }, true)).toBe('unreadable')
        expect(layoutBadge('shipped', nothing, { personal: false, main: true }, true)).toBe('unreadable')
    })

    it('stays quiet about an unreadable project layout that was outranked anyway', () => {
        // A personal layout is on screen; whether the project's parses changes nothing for this
        // operator, and hijacking the badge would hide which layout they are actually looking at.
        expect(
            layoutBadge('personal', { personal: layout('mine'), main: null }, { personal: true, main: true }, true)
        ).toBe('personal')
    })
})

describe('the layout picker', () => {
    const layout = (id: string): ParsedSavedLayout => ({
        version: 2,
        panels: [{ id, title: id, table: 'conversations', config: {} }],
    })
    const mine = layout('mine')
    const project = layout('project')

    it('reads a stored preference back as a source, and anything else as none', () => {
        expect(parseLayoutSource('main')).toBe('main')
        expect(parseLayoutSource('browser')).toBeNull()
        expect(parseLayoutSource('default')).toBeNull()
        expect(parseLayoutSource(null)).toBeNull()
    })

    it('says which sources have something to show, with the shipped panels always there', () => {
        expect(availableLayoutSources({ personal: null, main: project })).toEqual({
            personal: false,
            main: true,
            shipped: true,
        })
    })

    it('honours a preference whose layout exists', () => {
        expect(effectiveLayoutSource('main', { personal: mine, main: project })).toBe('main')
        expect(effectiveLayoutSource('shipped', { personal: mine, main: project })).toBe('shipped')
    })

    it('falls back to the ordinary precedence when the preferred layout is gone', () => {
        // The project layout was deleted by someone else; the preference outlived it.
        expect(effectiveLayoutSource('main', { personal: mine, main: null })).toBe('personal')
        expect(effectiveLayoutSource('personal', { personal: null, main: project })).toBe('main')
        expect(effectiveLayoutSource(null, { personal: null, main: null })).toBe('shipped')
    })

    it('names the layout a source stands for, and none for the shipped panels', () => {
        const layouts = { personal: mine, main: project }
        expect(layoutForSource('personal', layouts)).toBe(mine)
        expect(layoutForSource('main', layouts)).toBe(project)
        expect(layoutForSource('shipped', layouts)).toBeNull()
    })
})

describe('project layout provenance', () => {
    it('says nothing when the launcher reported no author', () => {
        expect(describeProvenance(undefined)).toBe('')
        expect(describeProvenance({})).toBe('')
        expect(describeProvenance({ at: '2026-09-14T10:00:00Z' })).toBe('')
    })

    it('names the author and localises the date', () => {
        const when = new Date('2026-09-14T10:00:00Z').toLocaleString('en-GB')
        expect(describeProvenance({ by: 'ops@example.test', at: '2026-09-14T10:00:00Z' }, 'en-GB')).toBe(
            ` Last saved by ops@example.test on ${when}.`
        )
    })

    it('keeps the author when the date is missing or unreadable', () => {
        expect(describeProvenance({ by: 'ops' })).toBe(' Last saved by ops.')
        expect(describeProvenance({ by: 'ops', at: 'not a date' })).toBe(' Last saved by ops.')
    })
})

describe('panels whose data did not load', () => {
    const panel = (id: string, table: string) => ({ id, title: id, table, config: {} })

    it('hides only the panels on a missing table and keeps every other panel', () => {
        const { live, dormant } = partitionPanels(
            [panel('a', 'turns'), panel('b', 'shop.orders'), panel('c', 'business_turns')],
            new Set(['turns', 'business_turns'])
        )
        expect(live.map((p) => p.id)).toEqual(['a', 'c'])
        expect(dormant.map((p) => p.id)).toEqual(['b'])
    })

    it('stores dormant panels back with the layout rather than deleting them', () => {
        const kept = withDormant([panel('a', 'turns')], [panel('b', 'shop.orders'), panel('a', 'turns')])
        expect(kept.map((p) => [p.id, p.table])).toEqual([
            ['a', 'turns'],
            ['b', 'shop.orders'],
        ])
    })
})
