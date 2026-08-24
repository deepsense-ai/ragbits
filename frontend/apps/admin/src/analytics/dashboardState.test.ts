import { describe, expect, it } from 'vitest'

import {
    assertCurrentAnalyticsPayload,
    layoutBadge,
    LoadCoordinator,
    parseLayoutValue,
    parseSavedLayout,
    resettable,
    resolveLayout,
    type ParsedSavedLayout,
} from './dashboardState'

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

describe('layout precedence', () => {
    const layout = (id: string): ParsedSavedLayout => ({
        version: 2,
        panels: [{ id, title: id, table: 'conversations', config: {} }],
    })

    it("prefers this operator's own layout over everything else", () => {
        expect(
            resolveLayout({ personal: layout('mine'), main: layout('project') }, layout('browser'))
        ).toEqual({ layout: layout('mine'), source: 'personal' })
    })

    it("treats this browser's older copy as standing in for a personal layout", () => {
        expect(resolveLayout({ personal: null, main: layout('project') }, layout('browser'))).toEqual({
            layout: layout('browser'),
            source: 'browser',
        })
    })

    it('falls back to the project layout for an operator who saved nothing', () => {
        expect(resolveLayout({ personal: null, main: layout('project') }, null)).toEqual({
            layout: layout('project'),
            source: 'main',
        })
    })

    it('resolves to no layout at all, leaving the shipped panels to the caller', () => {
        expect(resolveLayout({ personal: null, main: null }, null)).toEqual({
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

describe('what the reset controls can forget', () => {
    it('offers nothing when nothing is stored anywhere', () => {
        expect(resettable({ personal: false, main: false }, false)).toEqual({ personal: false, main: false })
    })

    it("counts this browser's legacy copy as something reset mine has to clear", () => {
        expect(resettable({ personal: false, main: false }, true)).toEqual({ personal: true, main: false })
    })

    it('stays available for a stored layout too corrupt to parse, which is the only way to be rid of it', () => {
        // `held` says the launcher has an entry; whether it parsed is beside the point for deleting.
        expect(resettable({ personal: true, main: true }, false)).toEqual({ personal: true, main: true })
    })
})
