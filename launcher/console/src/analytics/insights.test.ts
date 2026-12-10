/**
 * The Analytics page's side of the Insights contract, through its public seams: the dataset source
 * reading the contract's fixture datasets, the summary built from a load, the page scope, the
 * shipped Insights layout and the drill-in plan.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DATASET_FIXTURES, LINKS_FIXTURE, READINESS_FIXTURE } from '../insights/fixtures'
import { parseAnalyticsLink } from '../insights/contract'
import { datasetSource, parseDiscovery, scopeDataset, type DatasetDescriptor } from './datasets'
import { describePlan, planDrillIn } from './drillIn'
import { count, insightsSummary, type QualitySection } from './insightsSummaryState'
import { nativeOutcomes, nativeTables, type FactsPayload } from './nativeSource'
import { describeScopeNote, UNSCOPED, type PageScope } from './scope'
import { applyPreset, combineLoads, type LoadedTable, type PanelSpec, type ProjectCapabilities } from './sources'

type FixtureId = keyof typeof DATASET_FIXTURES

const PROJECT: ProjectCapabilities = { name: 'support', native: false, datasets: true }

/** A contract fixture as a discovery descriptor: its frozen columns and metrics, its panel ids. */
function descriptorOf(id: FixtureId) {
    const fixture = DATASET_FIXTURES[id]
    return {
        id,
        version: 1,
        title: id,
        description: fixture.grain,
        columns: fixture.columns,
        metrics: fixture.metrics,
        panels: fixture.panels.map((panel) => ({
            id: panel,
            title: panel,
            plugin: 'Datagrid',
            columns: [],
            group_by: [],
            split_by: [],
            aggregates: {},
            sort: [],
            filter: [],
            time_bucket: null,
            width: 6,
            height: 5,
        })),
        limits: { default_rows: 1000, max_rows: 1000, deadline_seconds: 10, max_filters: 16 },
    }
}

type Answer = { rows: Record<string, unknown>[]; metrics: Record<string, number | null>; stats?: Partial<Record<string, unknown>> }

function answerOf(id: FixtureId, change?: (answer: Answer) => Answer) {
    const result = DATASET_FIXTURES[id].result as unknown as Answer & { truncated: boolean; complete: boolean; total_rows: number }
    const base: Answer = { rows: result.rows, metrics: result.metrics }
    const answer = change ? change(base) : base
    return {
        dataset: { id, version: 1 },
        rows: answer.rows,
        metrics: answer.metrics,
        stats: {
            returned_rows: answer.rows.length,
            limit: 1000,
            truncated: false,
            complete: true,
            total_rows: answer.rows.length,
            stop_reason: null,
            ...answer.stats,
        },
    }
}

/**
 * The launcher, answering discovery with the given fixture datasets and each read from `reads`
 * (default: the fixture's own answer). Returns the bodies it was posted.
 */
function serve(ids: FixtureId[], reads: Partial<Record<FixtureId, () => Response>> = {}, extra: Record<string, unknown> = {}) {
    const posted: { id: string; body: Record<string, unknown> }[] = []
    vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string, init?: RequestInit) => {
            if (url.endsWith('/analytics/datasets')) {
                const discovery = { schema_version: 1, datasets: ids.map(descriptorOf), insights: READINESS_FIXTURE.modules.analytics, ...extra }
                return new Response(JSON.stringify(discovery))
            }
            const id = decodeURIComponent(url.split('/analytics/datasets/')[1].replace(/\/query$/, '')) as FixtureId
            posted.push({ id, body: JSON.parse(String(init?.body)) })
            return reads[id]?.() ?? new Response(JSON.stringify(answerOf(id)))
        })
    )
    return posted
}

async function summaryOf(ids: FixtureId[], reads?: Partial<Record<FixtureId, () => Response>>, scope: PageScope = UNSCOPED) {
    serve(ids, reads)
    const load = await datasetSource.load(PROJECT, new AbortController().signal, scope)
    return { load: load!, summary: insightsSummary(combineLoads([load!])) }
}

function section(sections: QualitySection[], id: QualitySection['id']): QualitySection {
    return sections.find((candidate) => candidate.id === id)!
}

function tile(of: QualitySection, label: string) {
    return of.tiles.find((candidate) => candidate.label === label)
}

afterEach(() => vi.unstubAllGlobals())

const ALL: FixtureId[] = ['evaluations.scores', 'evaluations.batch_scores', 'feedback.conversation_ratings', 'simulations.runs']

describe('the Insights summary over the contract fixtures', () => {
    it('reads every count from the provider and never turns an error into a zero', async () => {
        const { summary } = await summaryOf(ALL)
        const online = section(summary.sections, 'evaluations')
        expect(online.state).toBe('loaded')
        expect(tile(online, 'Scored checks')?.value).toBe('4')
        expect(tile(online, 'Errored checks')).toMatchObject({ value: '1', tone: 'warn' })
        expect(tile(online, 'Stale scores')?.value).toBe('1')
        // Two checks per conversation: c2's errored judge is in neither side of the pass rate.
        expect(tile(online, 'Pass rate')).toMatchObject({ value: '50%', detail: '2 of 4 judged checks' })
        // Means stay per metric and version, over scored rows only.
        expect(online.breakdown?.title).toMatch(/latest snapshot/)
        expect(online.breakdown?.rows).toEqual([
            { label: 'llm_judge.groundedness (groundedness@2)', value: '3.00', detail: '1–5 · mean of 2 scored · 1 errored, not counted' },
            { label: 'assistant_contains (1)', value: '0.50', detail: '0–1 · mean of 2 scored' },
        ])
    })

    it('keeps a zero rating a rating and an unrated conversation out of every rating figure', async () => {
        const { summary } = await summaryOf(ALL)
        const ratings = section(summary.sections, 'ratings')
        expect(tile(ratings, 'Rated conversations')?.value).toBe('4')
        expect(tile(ratings, 'Mean rating')?.value).toBe('3.00 / 5')
        expect(tile(ratings, 'Zero ratings')?.value).toBe('1')
        expect(tile(ratings, 'Unrated conversations')?.value).toBe('2')
        expect(ratings.breakdown?.title).toBe('Rating distribution — of 4 rated conversations (1 kept after erasure)')
        expect(ratings.breakdown?.rows.map((row) => row.value)).toEqual(['1', '0', '0', '1', '1', '1'])
    })

    it('says an uncounted unrated population and ratings switched off in words', async () => {
        const unknown = await summaryOf(['feedback.conversation_ratings'], {
            'feedback.conversation_ratings': () =>
                new Response(JSON.stringify(answerOf('feedback.conversation_ratings', (a) => ({ ...a, metrics: { ...a.metrics, unrated: null } })))),
        })
        expect(tile(section(unknown.summary.sections, 'ratings'), 'Unrated conversations')?.value).toBe('not counted')

        const off = await summaryOf(['feedback.conversation_ratings'], {
            'feedback.conversation_ratings': () =>
                new Response(
                    JSON.stringify(
                        answerOf('feedback.conversation_ratings', () => ({
                            rows: [],
                            metrics: { rated: 0, mean_rating: null, zero_ratings: 0, unrated: null, enabled: 0 },
                        }))
                    )
                ),
        })
        const ratings = section(off.summary.sections, 'ratings')
        expect(ratings.state).toBe('empty')
        expect(ratings.message).toMatch(/not offered by this application/)
    })

    it('keeps simulated traffic apart from production', async () => {
        const { summary } = await summaryOf(ALL)
        const simulations = section(summary.sections, 'simulations')
        expect(simulations.population).toBe('simulation')
        expect(summary.sections.filter((s) => s.population === 'simulation').map((s) => s.id)).toEqual(['simulations'])
        expect(tile(simulations, 'Out of turns')?.value).toBe('1')
        expect(simulations.breakdown?.rows).toEqual([
            { label: 'support-staging', value: '4 runs', detail: '1 passed · 1 turn limit · 1 cancelled · 1 in progress' },
            { label: 'billing-staging', value: '1 run', detail: '1 error' },
        ])
    })

    it('tells a failed provider from a dataset the project does not offer', async () => {
        const { summary, load } = await summaryOf(['evaluations.scores', 'feedback.conversation_ratings'], {
            'feedback.conversation_ratings': () => new Response(JSON.stringify({ error: 'provider_failed', detail: 'the dataset provider failed' }), { status: 502 }),
        })
        const ratings = section(summary.sections, 'ratings')
        expect(ratings.state).toBe('failed')
        expect(ratings.message).toMatch(/provider failed — the dataset provider failed.*not missing data/)
        expect(ratings.tiles).toEqual([])
        const simulations = section(summary.sections, 'simulations')
        expect(simulations.state).toBe('absent')
        expect(simulations.message).toMatch(/not installed/)
        // The failure is in the status line too, and no empty table stands in for it.
        expect(load.warn).toBe(true)
        expect(load.tables.map((table) => table.key)).toEqual(['evaluations.scores'])
    })

    it('marks a truncated read and a stopped scan, and qualifies what it derived from rows', async () => {
        const { summary } = await summaryOf(['evaluations.scores'], {
            'evaluations.scores': () =>
                new Response(
                    JSON.stringify(
                        answerOf('evaluations.scores', (a) => ({
                            ...a,
                            rows: a.rows.slice(0, 3),
                            stats: { truncated: true, complete: false, total_rows: null, stop_reason: 'deadline' },
                        }))
                    )
                ),
        })
        const online = section(summary.sections, 'evaluations')
        expect(online.notes).toEqual([
            'Truncated: 3 rows returned — figures derived from rows cover only those.',
            'Incomplete: the scan stopped (deadline) — totals cover only what was read.',
        ])
        expect(tile(online, 'Pass rate')).toMatchObject({ value: '100%', detail: '2 of 2 judged checks in the returned rows', tone: 'warn' })
        expect(online.breakdown?.caveat).toMatch(/returned rows only/)
        // The provider's counts are still its counts.
        expect(tile(online, 'Scored checks')?.value).toBe('4')
    })

    it('passes the module readiness through for the page header', async () => {
        const { summary } = await summaryOf(ALL)
        expect(summary.readiness).toEqual(READINESS_FIXTURE.modules.analytics)
    })

    it('says unknown, never 0, for a population metric the provider could not count', () => {
        expect(count(null)).toBe('unknown')
        expect(count(undefined)).toBe('—')
        expect(count(0)).toBe('0')
    })
})

// --- annotations: several labels per conversation ------------------------------------------------

const facts = {
    scope: { all_tenants: true, agents: ['support'], limit: 10, source: 'host' },
    stats: {
        total_conversations: 3, scanned_conversations: 3, returned_conversations: 3, returned_rows: 9,
        annotated_conversations: 2, annotation_facts: 5, returned_annotation_facts: 5, inexact_time_facts: 0,
        truncated: false, summary_complete: true, stop_reason: null,
    },
    dimensions: ['topic'],
    label_columns: ['ann_topic'],
    totals: { conversations: 3, turns: 3, messages: 6, total_tokens: 30, cost_usd: 3 },
    conversations: [
        { tenant_id: 't', conversation_id: 'a', agent: 'support', annotated: 2, cost_usd: 1, created_at: '2026-11-10T00:00:00Z' },
        { tenant_id: 't', conversation_id: 'b', agent: 'billing', annotated: 1, cost_usd: 1, created_at: '2026-11-15T00:00:00Z' },
        { tenant_id: 't', conversation_id: 'c', agent: 'support', annotated: 0, cost_usd: 1, created_at: '2026-11-15T12:00:00Z' },
    ],
    turns: [],
    annotations: [
        // `a` carries two topics now and once carried a third.
        { tenant_id: 't', conversation_id: 'a', agent: 'support', dimension: 'topic', label: 'billing', role: 'main', is_current: 1, conv_created_at: '2026-11-10T00:00:00Z' },
        { tenant_id: 't', conversation_id: 'a', agent: 'support', dimension: 'topic', label: 'refund', role: 'additional', is_current: 1, conv_created_at: '2026-11-10T00:00:00Z' },
        { tenant_id: 't', conversation_id: 'a', agent: 'support', dimension: 'topic', label: 'login', role: 'seen_only', is_current: 0, conv_created_at: '2026-11-10T00:00:00Z' },
        { tenant_id: 't', conversation_id: 'a', agent: 'support', dimension: 'language', label: 'en', role: 'main', is_current: 1, conv_created_at: '2026-11-10T00:00:00Z' },
        { tenant_id: 't', conversation_id: 'b', agent: 'billing', dimension: 'topic', label: 'billing', role: 'main', is_current: 1, conv_created_at: '2026-11-15T00:00:00Z' },
    ],
    subagents: [],
} as unknown as FactsPayload

describe('annotation coverage and label distribution', () => {
    it('counts conversations, not label rows, and keeps a held-before label out of the current ones', () => {
        const summary = insightsSummary({ outcomes: nativeOutcomes(facts, nativeTables(facts)) })
        const annotations = section(summary.sections, 'annotations')
        expect(tile(annotations, 'Annotated conversations')).toMatchObject({ value: '2', detail: '66.7% of 3 conversations' })
        expect(tile(annotations, 'Not annotated')?.value).toBe('1')
        expect(annotations.breakdown?.rows).toEqual([
            { label: 'topic · billing', value: '2' },
            { label: 'language · en', value: '1' },
            { label: 'topic · refund', value: '1' },
        ])
        // The coverage of online scores is against the same conversations.
        const evaluations = section(summary.sections, 'evaluations')
        expect(evaluations.state).toBe('absent')
    })
})

// --- the page scope ------------------------------------------------------------------------------

describe('the page scope', () => {
    const descriptor = (id: FixtureId) => parseDiscovery({ schema_version: 1, datasets: [descriptorOf(id)] }).datasets[0]
    const NOW = new Date('2026-11-16T00:00:00Z')

    it('asks the provider when the column accepts the filter, and marks a dataset without the column', () => {
        const scope: PageScope = { agent: 'support', since: '7d' }
        expect(scopeDataset(descriptor('feedback.conversation_ratings'), scope, NOW)).toMatchObject({
            filters: [
                { column: 'agent', op: 'eq', value: 'support' },
                { column: 'rated_at', op: 'gte', value: '2026-11-09T00:00:00.000Z' },
            ],
            note: { agent: 'server', time: 'server' },
        })
        const simulations = scopeDataset(descriptor('simulations.runs'), scope, NOW)
        expect(simulations.note).toEqual({ agent: 'unsupported', time: 'server' })
        expect(simulations.filters.map((filter) => filter.column)).toEqual(['created_at'])
        expect(describeScopeNote('Simulation runs', simulations.note)).toBe('Simulation runs: no agent column — every agent shown')
    })

    it('narrows a column without a server filter over the returned rows, and says the totals are unscoped', () => {
        const plain = { ...descriptorOf('feedback.conversation_ratings'), id: 'shop.ratings' }
        plain.columns = plain.columns.map((column) => ({ ...column, filters: [] }))
        const scoped = scopeDataset(parseDiscovery({ schema_version: 1, datasets: [plain] }).datasets[0], { agent: 'support', since: 'all' }, NOW)
        expect(scoped).toMatchObject({ filters: [], note: { agent: 'browser', time: 'unused' } })
        expect(describeScopeNote('Ratings', scoped.note)).toBe('Ratings: agent filtered over the returned rows; totals are unscoped')
    })

    it('sends the scope with every dataset read and keeps the rows the provider returned', async () => {
        const posted = serve(['feedback.conversation_ratings', 'simulations.runs'])
        const load = await datasetSource.load(PROJECT, new AbortController().signal, { agent: 'support', since: 'all' })
        expect(posted.find((call) => call.id === 'feedback.conversation_ratings')?.body).toEqual({
            limit: 1000,
            filters: [{ column: 'agent', op: 'eq', value: 'support' }],
        })
        expect(posted.find((call) => call.id === 'simulations.runs')?.body).toEqual({ limit: 1000 })
        expect(load!.summary).toContain('simulations.runs: no agent column — every agent shown')
        expect(load!.warn).toBe(true)
        expect(load!.agents).toEqual(['support', 'billing'])
    })

    it('narrows the native facts in the browser, every table by its own time column', () => {
        const tables = nativeTables(facts, { agent: 'support', since: '24h' }, new Date('2026-11-16T00:00:00Z'))
        const keys = (key: string) => tables.find((table) => table.key === key)!.rows.map((row) => row.conversation_id)
        expect(keys('conversations')).toEqual(['c'])
        expect(keys('annotations')).toEqual([])
        expect(tables[0].scope).toEqual({ agent: 'browser', time: 'browser' })
    })
})

// --- the shipped Insights layout ------------------------------------------------------------------

describe('the application shipped Insights layout', () => {
    const panels: PanelSpec[] = ['conversation-pivot', 'spend-per-day', 'evaluations.scores/pass-rate', 'feedback.conversation_ratings/rating-distribution'].map(
        (id) => ({ id, title: id, table: 'x', config: {} })
    )

    it('opens the named panels first, skips one whose dataset did not load, and keeps the rest unless told not to', () => {
        const preset = { title: 'Quality', panels: ['evaluations.scores/pass-rate', 'simulations.runs/outcomes-per-target', 'conversation-pivot'], rest: true }
        expect(applyPreset(panels, preset).map((panel) => panel.id)).toEqual([
            'evaluations.scores/pass-rate',
            'conversation-pivot',
            'spend-per-day',
            'feedback.conversation_ratings/rating-distribution',
        ])
        expect(applyPreset(panels, { ...preset, rest: false }).map((panel) => panel.id)).toEqual(['evaluations.scores/pass-rate', 'conversation-pivot'])
    })

    it('reads the layout from discovery, and reports an unreadable one instead of guessing', async () => {
        serve(['evaluations.scores'], {}, { layout: { title: 'Quality', panels: ['evaluations.scores/pass-rate'], rest: false } })
        const load = await datasetSource.load(PROJECT, new AbortController().signal)
        const combined = combineLoads([load!])
        expect(combined.preset).toEqual({ title: 'Quality', panels: ['evaluations.scores/pass-rate'], rest: false })
        expect(combined.defaults.map((panel) => panel.id)).toEqual(['evaluations.scores/pass-rate'])

        serve(['evaluations.scores'], {}, { layout: { title: 'Quality', panels: ['../etc'], rest: false } })
        const broken = await datasetSource.load(PROJECT, new AbortController().signal)
        expect(broken!.preset).toBeUndefined()
        expect(broken!.summary).toContain('the shipped Insights layout is unreadable')
        expect(combineLoads([broken!]).defaults).toHaveLength(4)
    })
})

// --- drill-in -------------------------------------------------------------------------------------

describe('the Analytics drill-in', () => {
    const link = (index: number) => parseAnalyticsLink(new URL(LINKS_FIXTURE.examples[index].href, 'http://x').search)!

    async function tableOf(id: FixtureId): Promise<LoadedTable> {
        serve([id])
        const load = await datasetSource.load(PROJECT, new AbortController().signal)
        return load!.tables[0]
    }

    it('applies a filter server-side when the dataset accepts it', async () => {
        const table = await tableOf('feedback.conversation_ratings')
        const plan = planDrillIn(link(0).filters, table)
        expect(plan.server).toEqual([
            ['rating', 'gte', 3],
            ['agent', 'eq', 'support'],
        ])
        expect(plan.pivot).toEqual([])
        expect(describePlan('Ratings', plan)).toBe('Drill-in on Ratings · by the provider: rating ≥ 3, agent = support')
    })

    it('re-reads the dataset narrowed by its provider for the drill-in panel', async () => {
        const table = await tableOf('feedback.conversation_ratings')
        const posted = serve(['feedback.conversation_ratings'])
        const narrowed = await table.requery!([['rating', 'gte', 3]], new AbortController().signal)
        expect(posted[0].body).toEqual({ limit: 1000, filters: [{ column: 'rating', op: 'gte', value: 3 }] })
        expect(narrowed.outcome.state).toBe('loaded')
        expect(narrowed.table.key).toBe('feedback.conversation_ratings')
    })

    it('falls back to a pivot filter on a native table, and shows an unknown column as not applied', () => {
        const annotations = nativeTables(facts).find((table) => table.key === 'annotations')!
        const plan = planDrillIn([...link(1).filters, ['severity', 'eq', 'high']], annotations)
        expect(plan.server).toEqual([])
        expect(plan.pivot.map((item) => item.config)).toEqual([
            ['dimension', '==', 'topic'],
            ['label', '==', 'billing'],
            ['role', 'in', ['main', 'additional']],
        ])
        expect(plan.unsupported).toEqual([{ filter: ['severity', 'eq', 'high'], reason: 'Annotations has no column severity' }])
        expect(describePlan('Annotations', plan)).toMatch(/NOT APPLIED: severity = high \(Annotations has no column severity\)/)
    })

    it('reads a plain address as no drill-in, so the saved layout opens', () => {
        expect(parseAnalyticsLink('')).toBeNull()
    })
})

describe('discovery', () => {
    it('keeps a project without readiness readable', () => {
        expect(parseDiscovery({ schema_version: 1, datasets: [] }).readiness).toBeNull()
        const ready = parseDiscovery({ schema_version: 1, datasets: [], insights: READINESS_FIXTURE.modules.analytics })
        expect(ready.readiness?.state).toBe('ready')
    })

    it('still loads a descriptor shaped like the contract fixtures', () => {
        const { datasets } = parseDiscovery({ schema_version: 1, datasets: ALL.map(descriptorOf) })
        expect(datasets.map((dataset: DatasetDescriptor) => dataset.id)).toEqual(ALL)
    })
})

describe('a contributing extension switched off and on again', () => {
    it('keeps its saved panels dormant, saves them back, and draws them again when it returns', async () => {
        const { partitionPanels, withDormant } = await import('./dashboardState')
        const saved = [
            { id: 'conversation-pivot', title: 'pivot', table: 'conversations', config: {} },
            { id: 'feedback.conversation_ratings/rating-distribution', title: 'ratings', table: 'feedback.conversation_ratings', config: {} },
        ]
        serve(['evaluations.scores'])
        const off = combineLoads([(await datasetSource.load(PROJECT, new AbortController().signal))!])
        const hidden = partitionPanels(saved, new Set([...off.tables.map((t) => t.key), 'conversations']))
        expect(hidden.dormant.map((panel) => panel.id)).toEqual(['feedback.conversation_ratings/rating-distribution'])
        // Saving while it is off writes the dormant panel back unchanged.
        const stored = withDormant(hidden.live, hidden.dormant)
        expect(stored).toEqual(saved)

        serve(['evaluations.scores', 'feedback.conversation_ratings'])
        const on = combineLoads([(await datasetSource.load(PROJECT, new AbortController().signal))!])
        expect(partitionPanels(stored, new Set([...on.tables.map((t) => t.key), 'conversations'])).dormant).toEqual([])
        expect(section(insightsSummary(on).sections, 'ratings').state).toBe('loaded')
    })
})
