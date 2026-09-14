import { describe, expect, it } from 'vitest'

import {
    assertCurrentAnalyticsPayload,
    availableLayoutSources,
    describeBusiness,
    describeProvenance,
    effectiveLayoutSource,
    layoutBadge,
    layoutForSource,
    LoadCoordinator,
    parseLayoutSource,
    parseLayoutValue,
    parseSavedLayout,
    resettable,
    resolveLayout,
    type BusinessSummary,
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

describe('the layout picker', () => {
    const layout = (id: string): ParsedSavedLayout => ({
        version: 2,
        panels: [{ id, title: id, table: 'conversations', config: {} }],
    })
    const mine = layout('mine')
    const project = layout('project')
    const browser = layout('browser')

    it('reads a stored preference back as a source, and anything else as none', () => {
        expect(parseLayoutSource('main')).toBe('main')
        expect(parseLayoutSource('browser')).toBe('browser')
        expect(parseLayoutSource('default')).toBeNull()
        expect(parseLayoutSource(null)).toBeNull()
    })

    it('says which sources have something to show, with the shipped panels always there', () => {
        expect(availableLayoutSources({ personal: null, main: project }, null)).toEqual({
            personal: false,
            browser: false,
            main: true,
            shipped: true,
        })
    })

    it('honours a preference whose layout exists', () => {
        expect(effectiveLayoutSource('main', { personal: mine, main: project }, null)).toBe('main')
        expect(effectiveLayoutSource('shipped', { personal: mine, main: project }, null)).toBe('shipped')
        expect(effectiveLayoutSource('browser', { personal: mine, main: null }, browser)).toBe('browser')
    })

    it('falls back to the ordinary precedence when the preferred layout is gone', () => {
        // The project layout was deleted by someone else; the preference outlived it.
        expect(effectiveLayoutSource('main', { personal: mine, main: null }, null)).toBe('personal')
        expect(effectiveLayoutSource('personal', { personal: null, main: project }, null)).toBe('main')
        expect(effectiveLayoutSource(null, { personal: null, main: null }, null)).toBe('shipped')
    })

    it('names the layout a source stands for, and none for the shipped panels', () => {
        const layouts = { personal: mine, main: project }
        expect(layoutForSource('personal', layouts, browser)).toBe(mine)
        expect(layoutForSource('browser', layouts, browser)).toBe(browser)
        expect(layoutForSource('main', layouts, browser)).toBe(project)
        expect(layoutForSource('shipped', layouts, browser)).toBeNull()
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

describe('the historical and channel summary', () => {
    const business = (overrides: Partial<BusinessSummary['summary']> = {}, stats: Partial<BusinessSummary['stats']> = {}): BusinessSummary => ({
        stats: { limit: 5000, truncated: false, orphaned_annotations: 0, ...stats },
        summary: {
            total_conversations: 12,
            measured_conversations: 12,
            chat_turns: 40,
            turns_with_stats: 40,
            chat_turns_with_stats: 40,
            non_chat_sessions: 0,
            stats_coverage: 1,
            total_tokens: 12345,
            total_cost: 1.234,
            unpriced_calls: 0,
            annotated_turns: 40,
            annotation_coverage: 1,
            ...overrides,
        },
    })

    it('states the measured population and its cost in one compact line', () => {
        expect(describeBusiness(business())).toBe('12 conversations · 40 measured turns · $1.23 · 12,345 tokens')
    })

    it('never lets an unpriced call read as a free one', () => {
        expect(describeBusiness(business({ total_cost: null }))).toContain('no priced turns')
        expect(describeBusiness(business({ unpriced_calls: 3 }))).toContain('$1.23 (+3 unpriced)')
    })

    it('counts channel sessions without naming a product', () => {
        expect(describeBusiness(business({ non_chat_sessions: 4 }))).toContain('4 channel sessions')
    })

    it('explains what was left out rather than showing it as free and instant', () => {
        const line = describeBusiness(
            business({
                total_conversations: 20,
                chat_turns: 50,
                chat_turns_with_stats: 40,
                stats_coverage: 0.8,
                annotated_turns: 24,
                annotation_coverage: 0.6,
            })
        )
        expect(line).toContain('8 unmeasured conversations excluded')
        expect(line).toContain('measures cover 80% of 50 chat turns')
        expect(line).toContain('labels cover 60% of measured turns')
    })

    it('stays quiet about a coverage the backend could not define', () => {
        const line = describeBusiness(business({ chat_turns: 50, stats_coverage: null, annotated_turns: 10, annotation_coverage: null }))
        expect(line).not.toContain('cover')
    })

    it('warns about orphaned labels and a truncated scan', () => {
        const line = describeBusiness(business({}, { orphaned_annotations: 2, truncated: true }))
        expect(line).toContain('2 labels outlived their conversation')
        expect(line).toContain('TRUNCATED at 5000 rows per table — showing the most recent')
    })
})
