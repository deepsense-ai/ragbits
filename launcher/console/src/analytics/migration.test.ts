import { describe, expect, it } from 'vitest'
import { combineLoads, type SourceLoad } from './sources'
import { parseLayoutValue, partitionPanels, withDormant } from './dashboardState'

const dataset: SourceLoad = {
    tables: [{ key: 'hostapp.turns', legacyTables: ['business_turns'], title: 'Turns', schema: { at: 'datetime' }, rows: [{ at: '2026-09-14T00:00:00Z' }] }],
    defaults: [], summary: null, warn: false,
}

describe('dataset layout compatibility', () => {
    it('keeps personal, project and browser layout identities and configs intact', () => {
        const raw = { version: 2, panels: [
            { id: 'native', table: 'turns', title: 'Native', config: {} },
            { id: 'business-spend-per-day', table: 'business_turns', title: 'Spend', config: { group_by: ['day'] }, x: 3, y: 5, w: 6, h: 4 },
        ] }
        const loaded = combineLoads([dataset])
        const parsed = parseLayoutValue(raw)
        expect(parsed).toEqual(raw)
        if (parsed?.version !== 2) throw new Error('layout rejected')
        const { live, dormant } = partitionPanels(parsed.panels, new Set(loaded.tables.map((table) => table.key)))
        expect(live.map((panel) => panel.id)).toEqual(['business-spend-per-day'])
        expect(withDormant(live, dormant)).toHaveLength(2)
        expect(raw.panels[1].table).toBe('business_turns')
        expect(loaded.tables.find((table) => table.key === 'business_turns')?.rows).toEqual(dataset.tables[0].rows)
    })

    it('holds panels when datasets are unavailable and resolves their original keys on rollback', () => {
        const panel = { id: 'business-pivot', table: 'business_turns', title: 'Mine', config: {} }
        const unavailable = partitionPanels([panel], new Set())
        expect(withDormant([], unavailable.dormant)).toEqual([panel])
        expect(partitionPanels(unavailable.dormant, new Set(['business_turns'])).live).toEqual([panel])
        expect(parseLayoutValue({ 'All turns': { plugin: 'Datagrid' } })).toEqual({ version: 1, configs: { 'All turns': { plugin: 'Datagrid' } } })
    })
})
