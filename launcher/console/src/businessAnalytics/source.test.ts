import { afterEach, describe, expect, it, vi } from 'vitest'

import { businessSource, businessTables, describeBusiness, type BusinessSummary } from './source'
import type { AnalyticsPayload } from './dashboardState'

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

const payload = {
  scope: { limit: 10 },
  dimensions: ['topic'],
  label_columns: ['ann_topic'],
  schemas: {
    turns: { message_id: 'string', at: 'datetime', estimated_cost: 'float', duration_ms: 'integer', ann_topic: 'string', surface: 'string', total_tokens: 'integer', tool_call_count: 'integer', unpriced_calls: 'integer', ttft_ms: 'integer', session_key: 'string', user_email: 'string', conv_last_interaction_at: 'datetime' },
    llm_calls: { model: 'string', at: 'datetime' },
    tools: { tool: 'string', role: 'string', calls: 'integer', at: 'datetime' },
    annotations: { dimension: 'string', label: 'string', message_id: 'string', at: 'datetime' },
  },
  stats: { returned_rows: { turns: 1, llm_calls: 0, tools: 0, annotations: 0 }, returned_total: 1, limit: 10, truncated: true, summary_complete: true, orphaned_annotations: 0 },
  summary: {
    total_conversations: 1, measured_conversations: 1, chat_turns: 1, turns_with_stats: 1, chat_turns_with_stats: 1, non_chat_sessions: 0,
    stats_coverage: 1, total_tokens: 5, total_cost: 0.01, priced_turns: 1, unpriced_calls: 0, total_tool_calls: 0, annotated_conversations: 1,
    annotated_turns: 1, annotation_rows: 1, annotation_coverage: 1, first_measured_at: null, last_measured_at: null,
  },
  turns: [{ message_id: 'm1', at: '2026-01-01T00:00:00Z' }],
  llm_calls: [],
  tools: [],
  annotations: [],
} as unknown as AnalyticsPayload

const project = { name: 'hostapp', native: true, datasets: false }

afterEach(() => vi.unstubAllGlobals())

describe('the historical/channel compatibility source', () => {
  it('keeps the table keys and panel ids saved layouts already name', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(payload))))
    const load = await businessSource.load(project, new AbortController().signal)

    expect(load?.tables.map((table) => table.key)).toEqual(['business_turns', 'business_llm_calls', 'business_tools', 'business_annotations'])
    expect(load?.defaults.every((panel) => panel.id.startsWith('business-') && panel.table.startsWith('business_'))).toBe(true)
    expect(load?.summary).toContain('historical/channel: 1 conversations')
    expect(load?.warn).toBe(true)
    // It cannot open a conversation: these rows are not the launcher's transcripts.
    expect(businessTables(payload).every((table) => table.conversationLink === undefined)).toBe(true)
  })

  it('is a quiet note, not a failure, for a project that serves no business payload', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 404 })))
    const load = await businessSource.load(project, new AbortController().signal)
    expect(load).toEqual({ tables: [], defaults: [], summary: 'historical/channel data unavailable', warn: false })
  })

  it('imports panels saved by the retired business dashboard onto the unified table keys', async () => {
    const layouts = {
      personal: { version: 1, panels: [{ id: 'p', title: 'Tools', table: 'tools', config: { plugin: 'Y Bar' } }, { id: 'q', title: 'Old', table: 'conversations', config: {} }] },
      main: null,
    }
    vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify(url.endsWith('/layouts') ? layouts : payload))))
    const load = await businessSource.load(project, new AbortController().signal)
    expect(await load?.importPanels?.()).toEqual([{ table: 'business_tools', title: 'Tools', config: { plugin: 'Y Bar' } }])
  })
})
