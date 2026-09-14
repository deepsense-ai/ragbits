import { afterEach, describe, expect, it, vi } from 'vitest'
import { isSavedTableName, parseLayoutValue, parseSavedLayout, partitionPanels, withDormant } from './dashboardState'
import { datasetSource, describedDatasets, orderedDefaults, parseDescriptor, parseDiscovery, parseImports } from './datasets'
import { combineLoads, defaultsById, resolveTableKey, type SourceLoad } from './sources'

/**
 * An application that moved two tables it used to serve under `app_*` keys into datasets, with one
 * shipped panel on each, and a third panel on the first dataset ordered between them. Nothing here
 * is any real application's vocabulary: the console learns every mapping from the descriptor.
 */
const turns = {
    id: 'acme.turns',
    version: 1,
    title: 'Turns',
    description: 'One row per exchange.',
    legacy_tables: ['app_turns'],
    columns: [
        { name: 'at', type: 'datetime', title: 'at', role: 'time', filters: [], description: 'When it was asked.' },
        { name: 'cost', type: 'float', title: 'cost', role: 'value', filters: [] },
    ],
    metrics: [],
    panels: [
        { id: 'pivot', title: 'All turns', plugin: 'Datagrid', columns: [], group_by: [], split_by: [], aggregates: {}, sort: [['at', 'desc']], filter: [], time_bucket: null, width: 12, height: 7, legacy_ids: ['app-turn-pivot'], order: 1 },
        { id: 'spend', title: 'Spend per day', plugin: 'Y Line', columns: ['cost'], group_by: ['day'], split_by: [], aggregates: {}, sort: [], filter: [], time_bucket: { column: 'at', unit: 'D', name: 'day' }, width: 6, height: 5, legacy_ids: ['app-spend-per-day'], order: 3 },
    ],
    limits: { default_rows: 10, max_rows: 10 },
}
const calls = {
    ...turns,
    id: 'acme.calls',
    title: 'Model calls',
    legacy_tables: ['app_calls'],
    panels: [{ ...turns.panels[0], id: 'by-model', title: 'Cost by model', legacy_ids: ['app-cost-by-model'], order: 2 }],
}

function loadOf(...descriptors: (typeof turns)[]): SourceLoad {
    const parsed = descriptors.map(parseDescriptor)
    return {
        tables: parsed.map((dataset) => ({ key: dataset.id, legacyTables: dataset.legacy_tables, title: dataset.title, schema: {}, rows: [{ cost: 1 }] })),
        defaults: orderedDefaults(parsed),
        summary: null,
        warn: false,
    }
}

const native: SourceLoad = {
    tables: [{ key: 'turns', title: 'Conversation turns', schema: {}, rows: [] }],
    defaults: [{ id: 'native-turns', title: 'Native', table: 'turns', config: {} }],
    summary: null,
    warn: false,
}

afterEach(() => vi.unstubAllGlobals())

describe('datasets replace retired application tables without rewriting saved layouts', () => {
    it('loads one table per dataset and resolves retired keys at lookup, so "Add panel" lists no duplicate', () => {
        const combined = combineLoads([native, loadOf(turns, calls)])
        expect(combined.tables.map((table) => table.key)).toEqual(['turns', 'acme.turns', 'acme.calls'])
        expect([...combined.aliases]).toEqual([
            ['app_turns', 'acme.turns'],
            ['app_calls', 'acme.calls'],
        ])
        expect(resolveTableKey(combined.aliases, 'app_turns')).toBe('acme.turns')
        expect(resolveTableKey(combined.aliases, 'turns')).toBe('turns')
        expect(combined.warn).toBe(false)
    })

    it('ships the declared panels once each, in declared order across datasets, after the native ones', () => {
        const combined = combineLoads([native, loadOf(turns, calls)])
        expect(combined.defaults.map((panel) => [panel.id, panel.table])).toEqual([
            ['native-turns', 'turns'],
            ['acme.turns/pivot', 'acme.turns'],
            ['acme.calls/by-model', 'acme.calls'],
            ['acme.turns/spend', 'acme.turns'],
        ])
    })

    it('keeps personal, project and browser-local layout ids, positions, configs and keys exactly as saved', () => {
        const raw = {
            version: 2,
            panels: [
                { id: 'native', table: 'turns', title: 'Native', config: {} },
                { id: 'app-spend-per-day', table: 'app_turns', title: 'My spend', config: { group_by: ['day'], plugin: 'Y Bar' }, x: 3, y: 5, w: 6, h: 4 },
                { id: 'custom-1', table: 'acme.calls', title: 'Mine', config: { plugin: 'Datagrid' }, x: 0, y: 9, w: 12, h: 5 },
            ],
        }
        const combined = combineLoads([native, loadOf(turns, calls)])
        // The launcher's store (personal and project) hands a parsed value; the browser copy a string.
        for (const parsed of [parseLayoutValue(structuredClone(raw)), parseSavedLayout(JSON.stringify(raw))]) {
            expect(parsed).toEqual(raw)
            if (parsed?.version !== 2) throw new Error('layout rejected')
            const readable = new Set([...combined.tables.map((table) => table.key), ...combined.aliases.keys()])
            const { live, dormant } = partitionPanels(parsed.panels, readable)
            expect(live.map((panel) => panel.id)).toEqual(['native', 'app-spend-per-day', 'custom-1'])
            expect(dormant).toEqual([])
            // Saving writes back what was read: no key, id, position or config is migrated in place.
            expect(withDormant(live, dormant)).toEqual(raw.panels)
        }
    })

    it('finds a saved shipped panel its fallback config by the legacy id the application declared', () => {
        const shipped = defaultsById(combineLoads([loadOf(turns, calls)]).defaults)
        expect(shipped.get('app-spend-per-day')?.id).toBe('acme.turns/spend')
        expect(shipped.get('app-spend-per-day')?.config).toMatchObject({ plugin: 'Y Line', group_by: ['day'], expressions: { day: `bucket("at", 'D')` } })
        expect(shipped.get('acme.calls/by-model')?.title).toBe('Cost by model')
        expect(shipped.has('app-unknown')).toBe(false)
    })

    it('holds panels dormant while a dataset is unavailable and draws them again when it returns', () => {
        const panel = { id: 'app-cost-by-model', table: 'app_calls', title: 'Mine', config: { plugin: 'Datagrid' } }
        const withoutCalls = combineLoads([native, loadOf(turns)])
        const readable = new Set([...withoutCalls.tables.map((table) => table.key), ...withoutCalls.aliases.keys()])
        const unavailable = partitionPanels([panel], readable)
        expect(unavailable.live).toEqual([])
        expect(withDormant([], unavailable.dormant)).toEqual([panel])
        const back = combineLoads([native, loadOf(turns, calls)])
        expect(partitionPanels(unavailable.dormant, new Set(back.aliases.keys())).live).toEqual([panel])
    })

    it('rolls back cleanly: a console without the dataset reads the untouched retired key, and unknown keys stay readable', () => {
        // A layout saved after this change still names `app_turns`; an older console that loads a
        // table under that key draws it, and one that loads nothing keeps it dormant.
        const saved = { version: 2, panels: [{ id: 'app-turn-pivot', table: 'app_turns', title: 'All', config: {} }] }
        const parsed = parseLayoutValue(saved)
        if (parsed?.version !== 2) throw new Error('layout rejected')
        expect(partitionPanels(parsed.panels, new Set(['app_turns'])).live).toHaveLength(1)
        expect(partitionPanels(parsed.panels, new Set()).dormant).toHaveLength(1)
        expect(isSavedTableName('some_retired_table')).toBe(true)
        expect(isSavedTableName('acme.turns')).toBe(true)
        expect(isSavedTableName('../facts')).toBe(false)
        expect(parseLayoutValue({ 'All turns': { plugin: 'Datagrid' } })).toEqual({ version: 1, configs: { 'All turns': { plugin: 'Datagrid' } } })
    })

    it('never lets a retired key shadow a loaded table or resolve to two datasets', () => {
        const clash = { ...calls, legacy_tables: ['app_turns', 'turns'] }
        const combined = combineLoads([native, loadOf(turns, clash)])
        expect(combined.aliases.get('app_turns')).toBe('acme.turns')
        expect(combined.aliases.has('turns')).toBe(false)
        expect(combined.warn).toBe(true)
        expect(combined.status).toContain('saved table turns is still loaded itself')
    })

    it('refuses malformed legacy ids and order, as the library does', () => {
        expect(() => parseDescriptor({ ...turns, panels: [{ ...turns.panels[0], legacy_ids: ['../x'] }] })).toThrow('legacy_ids')
        expect(() => parseDescriptor({ ...turns, panels: [{ ...turns.panels[0], order: 1.5 }] })).toThrow('order')
        const { legacy_ids: _ids, order: _order, ...plain } = turns.panels[0]
        expect(parseDescriptor({ ...turns, panels: [plain] }).panels[0]).toMatchObject({ legacy_ids: [], order: 0 })
    })
})

describe('the application layout import', () => {
    const discovery = { schema_version: 1, imports: true, datasets: [turns, calls] }
    const answer = { stats: { returned_rows: 0, limit: 10, truncated: false, complete: true, total_rows: null, stop_reason: null }, rows: [], metrics: {} }

    function serve(imports: Response) {
        const urls: string[] = []
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                urls.push(url)
                if (url.endsWith('/analytics/datasets')) return new Response(JSON.stringify(discovery))
                if (url.endsWith('/analytics/datasets/imports')) return imports
                return new Response(JSON.stringify(answer))
            })
        )
        return urls
    }

    it('is offered only when discovery says so, and reads mapped panels through the launcher', async () => {
        expect(parseDiscovery({ ...discovery, imports: undefined }).imports).toBe(false)
        const urls = serve(new Response(JSON.stringify({ panels: [{ dataset: 'acme.calls', title: 'Old', config: { plugin: 'Y Bar' } }] })))
        const load = await datasetSource.load({ name: 'acme', native: true, datasets: true }, new AbortController().signal)
        expect(load?.importPanels).toBeTypeOf('function')
        expect(await load!.importPanels!()).toEqual([{ table: 'acme.calls', title: 'Old', config: { plugin: 'Y Bar' } }])
        expect(urls.at(-1)).toBe('/deepsense/api/agents/acme/analytics/datasets/imports')
        // The guide describes the loaded datasets in the application's own words.
        expect(describedDatasets().map((dataset) => dataset.title)).toEqual(['Turns', 'Model calls'])
        expect(describedDatasets()[0].columns[0]).toEqual({ name: 'at', title: 'at', description: 'When it was asked.' })
    })

    it('reports an import failure as a failure, and an application without one as nothing to import', async () => {
        serve(new Response(JSON.stringify({ error: 'import_failed', detail: 'the layout import failed' }), { status: 502 }))
        const failing = await datasetSource.load({ name: 'acme', native: true, datasets: true }, new AbortController().signal)
        await expect(failing!.importPanels!()).rejects.toThrow('layout import failed')
        serve(new Response('', { status: 404 }))
        const absent = await datasetSource.load({ name: 'acme', native: true, datasets: true }, new AbortController().signal)
        expect(await absent!.importPanels!()).toBeNull()
    })

    it('refuses an imported panel on a dataset discovery never described', () => {
        expect(() => parseImports({ panels: [{ dataset: 'other.table', title: 'x', config: {} }] }, new Set(['acme.turns']))).toThrow('unknown dataset')
        expect(() => parseImports({ panels: [{ dataset: 'acme.turns', title: '', config: {} }] }, new Set(['acme.turns']))).toThrow('title')
    })
})
