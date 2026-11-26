import { afterEach, describe, expect, it, vi } from 'vitest'

import { describeFacts, nativePanels, nativeSource, nativeTables, type FactsPayload } from './nativeSource'

const payload = {
    scope: { all_tenants: true, agents: ['classifier'], limit: 10, source: 'host' },
    stats: {
        total_conversations: 3, scanned_conversations: 3, returned_conversations: 2, returned_rows: 9,
        annotated_conversations: 1, annotation_facts: 4, returned_annotation_facts: 4, inexact_time_facts: 0,
        truncated: true, summary_complete: true, stop_reason: null,
    },
    dimensions: ['topic'],
    label_columns: ['ann_topic'],
    totals: { conversations: 3, turns: 5, messages: 10, total_tokens: 1200, cost_usd: 0.4 },
    conversations: [{ tenant_id: 't', conversation_id: 'c', created_at: '2026-01-01T00:00:00Z', ann_topic: 'billing' }],
    turns: [],
    annotations: [],
    subagents: [],
    subagent_runs: [],
    spend: [],
} as unknown as FactsPayload

afterEach(() => vi.unstubAllGlobals())

describe('the native conversation source', () => {
    it('keeps the table names and panel ids every saved layout already holds', () => {
        expect(nativeTables(payload).map((table) => table.key)).toEqual(['conversations', 'turns', 'annotations', 'subagents', 'subagent_runs', 'spend'])
        expect(nativePanels(payload).map((panel) => panel.id)).toEqual([
            'conversation-pivot', 'spend-by-label', 'spend-per-day', 'tokens-label-cross', 'turn-duration-by-agent',
            'tokens-by-agent', 'annotation-label-distribution', 'labels-current-vs-ever', 'subagent-activity', 'subagent-run-health', 'subagent-run-outcomes',
            'spend-by-purpose', 'busiest-conversations',
        ])
    })

    it('ships a default panel splitting spend by call purpose', () => {
        const panel = nativePanels(payload).find((candidate) => candidate.table === 'spend')
        expect(panel?.config).toMatchObject({ group_by: ['purpose'], columns: ['cost_usd'] })
    })

    it('omits spend when the running host does not report that table', () => {
        const { spend: _spend, ...older } = payload
        expect(nativeTables(older as FactsPayload).map((table) => table.key)).not.toContain('spend')
    })

    it('adds the project label columns to the conversation schema and offers them first', () => {
        const [conversations] = nativeTables(payload)
        expect(conversations.schema.ann_topic).toBe('string')
        expect(conversations.preferredColumns).toEqual(['ann_topic'])
        expect(conversations.conversationLink).toEqual({ tenantColumn: 'tenant_id', idColumn: 'conversation_id' })
    })

    it('says a capped scan is truncated', () => {
        expect(describeFacts(payload)).toEqual({ text: expect.stringContaining('TRUNCATED: row limit 10'), warn: true })
    })

    it('is not read for a datasets-only project', async () => {
        const fetch = vi.fn()
        vi.stubGlobal('fetch', fetch)
        expect(await nativeSource.load({ name: 'shop', native: false, datasets: true }, new AbortController().signal)).toBeNull()
        expect(fetch).not.toHaveBeenCalled()
    })

    it('carries the launcher transcript reader through to row links', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(payload))))
        const load = await nativeSource.load({ name: 'travel', native: true, datasets: false }, new AbortController().signal)
        expect(load?.conversationReader).toBe('host')
    })
})
