import { afterEach, describe, expect, it, vi } from 'vitest'

// The wire answers of the two example applications, written by the library itself
// (`examples/analytics_datasets/fixtures.py`, pinned by `tests/test_analytics_datasets.py`). One console
// build has to render both — a support desk beside native analytics, and an orders shop without it.
import shopOrders from '../../../../examples/analytics_datasets/fixtures/shop_orders.json'
import supportDesk from '../../../../examples/analytics_datasets/fixtures/support_desk.json'
import {
    datasetSource,
    datasetTable,
    describeAnswer,
    orderedDefaults,
    panelSpec,
    parseAnswer,
    parseDescriptor,
    parseDiscovery,
    type DatasetDescriptor,
} from './datasets'
import { combineLoads, loadSources, type ProjectCapabilities } from './sources'

type Fixture = typeof supportDesk | typeof shopOrders

const EXAMPLES: [string, Fixture][] = [
    ['support desk', supportDesk],
    ['shop orders', shopOrders],
]

/** A project as the dashboard's discovery reads it from the fixture's public announcement. */
function projectOf(name: string, fixture: Fixture): ProjectCapabilities {
    const announced = fixture.features.analytics as { panel: { native: boolean }; datasets?: { endpoint: string } }
    return { name, native: announced.panel.native, datasets: typeof announced.datasets?.endpoint === 'string' }
}

/** The launcher, answering discovery and reads from a fixture. Records what was asked. */
function serve(fixture: Fixture, override?: (url: string) => Response | undefined) {
    const calls: { url: string; init?: RequestInit }[] = []
    vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string, init?: RequestInit) => {
            calls.push({ url, init })
            const replaced = override?.(url)
            if (replaced) return replaced
            if (url.endsWith('/analytics/datasets')) return new Response(JSON.stringify(fixture.discovery))
            const id = decodeURIComponent(url.split('/analytics/datasets/')[1].replace(/\/query$/, ''))
            const answer = (fixture.queries as Record<string, unknown>)[id]
            return answer ? new Response(JSON.stringify(answer)) : new Response('{"error":"unknown_dataset"}', { status: 404 })
        })
    )
    return calls
}

afterEach(() => vi.unstubAllGlobals())

describe('one console build renders both example applications', () => {
    it.each(EXAMPLES)('%s: discovery, tables, default panels and status come from its descriptors alone', async (name, fixture) => {
        const calls = serve(fixture)
        const project = projectOf(name, fixture)
        const load = await datasetSource.load(project, new AbortController().signal)
        const descriptor = fixture.discovery.datasets[0]

        expect(load).not.toBeNull()
        expect(load!.tables.map((table) => table.key)).toEqual([descriptor.id])
        expect(Object.keys(load!.tables[0].schema)).toEqual(descriptor.columns.map((column) => column.name))
        expect(load!.tables[0].rows).toHaveLength(fixture.queries[descriptor.id as keyof typeof fixture.queries]['stats']['returned_rows'])
        expect(load!.defaults.map((panel) => panel.id)).toEqual(descriptor.panels.map((panel) => `${descriptor.id}/${panel.id}`))
        expect(load!.defaults.every((panel) => panel.table === descriptor.id)).toBe(true)
        // Both fixtures are truncated on purpose: the page must say so, loudly.
        expect(load!.summary).toContain('TRUNCATED')
        expect(load!.warn).toBe(true)
        // Discovery is the launcher's authenticated route, and a read posts the declared default limit.
        expect(calls[0].url).toBe(`/api/agents/${name.replace(' ', '%20')}/analytics/datasets`)
        expect(calls[1].init?.method).toBe('POST')
        expect(JSON.parse(String(calls[1].init?.body))).toEqual({ limit: descriptor.limits.default_rows })
    })

    it('gives the two applications different tables, panels and conversation links from the same code', async () => {
        serve(supportDesk)
        const support = await datasetSource.load(projectOf('support', supportDesk), new AbortController().signal)
        serve(shopOrders)
        const shop = await datasetSource.load(projectOf('shop', shopOrders), new AbortController().signal)

        expect(support!.tables[0].key).toBe('support.conversations')
        expect(shop!.tables[0].key).toBe('shop.orders')
        expect(support!.tables[0].conversationLink).toEqual({ tenantColumn: 'tenant_id', idColumn: 'conversation_id' })
        expect(shop!.tables[0].conversationLink).toBeUndefined()
        expect(projectOf('support', supportDesk).native).toBe(true)
        expect(projectOf('shop', shopOrders).native).toBe(false)
    })

    it('orders panels across datasets and keeps declaration order for ties', () => {
        const shop = parseDescriptor(shopOrders.discovery.datasets[0])
        const support = parseDescriptor(supportDesk.discovery.datasets[0])
        shop.panels = [{ ...shop.panels[0], order: 2 }, { ...shop.panels[1], order: 1 }]
        support.panels = [{ ...support.panels[0], order: 1 }]

        expect(orderedDefaults([shop, support]).map((panel) => panel.id)).toEqual([
            shop.id + '/' + shop.panels[1].id,
            support.id + '/' + support.panels[0].id,
            shop.id + '/' + shop.panels[0].id,
        ])
    })

    it('turns a declarative time bucket into the pivot engine expression, never taking expression text', () => {
        const orders = parseDescriptor(shopOrders.discovery.datasets[0])
        const revenue = panelSpec(orders, orders.panels.find((panel) => panel.id === 'revenue-by-week')!)
        expect(revenue).toEqual({
            id: 'shop.orders/revenue-by-week',
            title: 'Revenue per week by region',
            table: 'shop.orders',
            w: 12,
            h: 5,
            config: {
                plugin: 'Y Line',
                columns: ['total_usd'],
                group_by: ['week'],
                split_by: ['region'],
                filter: [['refunded', '==', false]],
                expressions: { week: `bucket("placed_on", 'W')` },
            },
        })
    })

    it('formats each application its own metrics', () => {
        const orders = parseDescriptor(shopOrders.discovery.datasets[0])
        const line = describeAnswer(orders, parseAnswer(shopOrders.queries['shop.orders'], orders)).text
        expect(line).toBe('Orders: 30 rows · $79605.03 revenue · 600 orders · 6% refunded · TRUNCATED at 30 rows of 600')
        const support = parseDescriptor(supportDesk.discovery.datasets[0])
        expect(describeAnswer(support, parseAnswer(supportDesk.queries['support.conversations'], support)).text).toContain('79% resolved')
    })
})

describe('dataset descriptors are untrusted input', () => {
    const base = (): Record<string, unknown> => structuredClone(shopOrders.discovery.datasets[0]) as unknown as Record<string, unknown>

    it('refuses a discovery document in a schema version this console does not read, naming it', () => {
        expect(() => parseDiscovery({ schema_version: 2, datasets: [] })).toThrow('schema version 2')
    })

    it.each([
        ['an id without a namespace', (d: Record<string, unknown>) => (d.id = 'orders'), 'namespaced'],
        ['an unknown column type', (d: Record<string, unknown>) => ((d.columns as { type: string }[])[0].type = 'decimal'), 'type'],
        ['a panel naming a missing column', (d: Record<string, unknown>) => ((d.panels as { columns: string[] }[])[2].columns = ['nope']), 'unknown column'],
        ['an unsupported plugin', (d: Record<string, unknown>) => ((d.panels as { plugin: string }[])[0].plugin = 'Heatmap'), 'plugin'],
        ['a bucket over a non-datetime', (d: Record<string, unknown>) => ((d.panels as { time_bucket: { column: string } }[])[0].time_bucket.column = 'region'), 'datetime'],
        ['a column name that is not a plain name', (d: Record<string, unknown>) => ((d.columns as { name: string }[])[0].name = 'a"); alert(1); ("'), 'invalid name'],
    ])('rejects %s without costing the other datasets', (_label, mutate, reason) => {
        const broken = base()
        mutate(broken)
        const discovery = parseDiscovery({ schema_version: 1, datasets: [broken, supportDesk.discovery.datasets[0]] })
        expect(discovery.datasets.map((dataset) => dataset.id)).toEqual(['support.conversations'])
        expect(discovery.rejected).toHaveLength(1)
        expect(discovery.rejected[0].reason).toContain(reason)
    })

    it('refuses an answer carrying a column its descriptor never declared', () => {
        const orders = parseDescriptor(base())
        const answer = structuredClone(shopOrders.queries['shop.orders']) as { rows: Record<string, unknown>[] }
        answer.rows[0].secret = 'x'
        expect(() => parseAnswer(answer, orders)).toThrow('undeclared column')
    })
})

describe('the dataset source against a failing or absent application', () => {
    const project = projectOf('shop', shopOrders)

    it('asks nothing of a project that announced no datasets', async () => {
        const calls = serve(shopOrders)
        expect(await datasetSource.load({ ...project, datasets: false }, new AbortController().signal)).toBeNull()
        expect(calls).toHaveLength(0)
    })

    it('reports a provider failure by dataset, distinctly from an empty table', async () => {
        serve(shopOrders, (url) =>
            url.endsWith('/query') ? new Response('{"error":"provider_failed","detail":"the dataset provider failed"}', { status: 502 }) : undefined
        )
        const load = await datasetSource.load(project, new AbortController().signal)
        expect(load!.tables).toEqual([])
        expect(load!.defaults).toEqual([])
        expect(load!.summary).toBe('Orders: provider failed — the dataset provider failed')
        expect(load!.warn).toBe(true)
    })

    it('shows an empty answer as zero rows, without a warning', async () => {
        const empty = { ...shopOrders.queries['shop.orders'], rows: [], metrics: {}, stats: { ...shopOrders.queries['shop.orders'].stats, returned_rows: 0, truncated: false, total_rows: 0 } }
        serve(shopOrders, (url) => (url.endsWith('/query') ? new Response(JSON.stringify(empty)) : undefined))
        const load = await datasetSource.load(project, new AbortController().signal)
        expect(load!.tables[0].rows).toEqual([])
        expect(load!.summary).toBe('Orders: 0 rows')
        expect(load!.warn).toBe(false)
    })

    it('says an incomplete scan covers only what it read', () => {
        const orders = parseDescriptor(shopOrders.discovery.datasets[0])
        const answer = parseAnswer({ ...shopOrders.queries['shop.orders'], stats: { ...shopOrders.queries['shop.orders'].stats, truncated: false, complete: false, stop_reason: 'deadline' } }, orders)
        expect(describeAnswer(orders, answer)).toEqual({ text: expect.stringContaining('INCOMPLETE: deadline'), warn: true })
    })

    it('surfaces a refused operator as access, not as data', async () => {
        serve(shopOrders, (url) => (url.endsWith('/query') ? new Response('{"error":"access_denied","detail":"finance only"}', { status: 403 }) : undefined))
        const load = await datasetSource.load(project, new AbortController().signal)
        expect(load!.summary).toBe('Orders: access refused — finance only')
    })

    it('treats a project that no longer serves discovery as having no datasets', async () => {
        serve(shopOrders, (url) => (url.endsWith('/analytics/datasets') ? new Response('', { status: 404 }) : undefined))
        expect(await datasetSource.load(project, new AbortController().signal)).toBeNull()
    })
})

describe('sources compose into one dashboard load', () => {
    const table = (key: string) => ({ key, title: key, schema: { a: 'string' as const }, rows: [] })
    const project = { name: 'p', native: true, datasets: true }

    it('keeps every other source when one throws, naming the one that failed', async () => {
        const loads = await loadSources(
            [
                { id: 'native', load: async () => Promise.reject(new Error('HTTP 503')) },
                { id: 'datasets', load: async () => ({ tables: [table('shop.orders')], defaults: [], summary: 'Orders: 1 rows', warn: false }) },
                { id: 'absent', load: async () => null },
            ],
            project,
            new AbortController().signal
        )
        const combined = combineLoads(loads)
        expect(combined.tables.map((t) => t.key)).toEqual(['shop.orders'])
        expect(combined.status).toBe('conversation analytics unavailable — HTTP 503 · Orders: 1 rows')
        expect(combined.warnings).toEqual(['conversation analytics unavailable — HTTP 503'])
        expect(combined.warn).toBe(true)
    })

    it('rethrows for a superseded load instead of reporting the abort as a failure', async () => {
        const controller = new AbortController()
        controller.abort()
        await expect(
            loadSources([{ id: 'datasets', load: async () => Promise.reject(new Error('aborted')) }], project, controller.signal)
        ).rejects.toThrow('aborted')
    })

    it('never lets a later source replace the data under a table key a layout already names', () => {
        const combined = combineLoads([
            { tables: [table('turns')], defaults: [{ id: 'x', title: 'x', table: 'turns', config: {} }], summary: null, warn: false },
            { tables: [table('turns')], defaults: [{ id: 'y', title: 'y', table: 'gone', config: {} }], summary: null, warn: false },
        ])
        expect(combined.tables).toHaveLength(1)
        expect(combined.defaults.map((panel) => panel.id)).toEqual(['x'])
        expect(combined.warn).toBe(true)
    })
})

describe('the dataset table', () => {
    it('prefers category and time columns in a panel picker', () => {
        const orders: DatasetDescriptor = parseDescriptor(shopOrders.discovery.datasets[0])
        const loaded = datasetTable(orders, parseAnswer(shopOrders.queries['shop.orders'], orders))
        expect(loaded.preferredColumns).toEqual(['placed_on', 'region', 'category', 'refunded'])
        expect(loaded.inferFromRows).toBeUndefined()
    })
})
