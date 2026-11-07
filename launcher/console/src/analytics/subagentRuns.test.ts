import { describe, expect, it } from 'vitest'

import { nativePanels, nativeTables, type FactsPayload } from './nativeSource'

/** The per-run sub-agent table (ADR 0251) as the native source serves it. */
const run = {
    tenant_id: 't', conversation_id: 'c', turn_index: 0, agent: 'orchestrator', run_id: 'r1',
    subagent: 'Researcher', depth: 0, outcome: 'failed', failed: 1, cancelled: 0, duration_ms: 25,
    started_at: '2026-11-07T10:00:00+00:00', at: '2026-11-07T10:00:00+00:00',
}

const payload = {
    scope: { all_tenants: true, agents: ['orchestrator'], limit: 10, source: 'host' },
    stats: {
        total_conversations: 1, scanned_conversations: 1, returned_conversations: 1, returned_rows: 4,
        annotated_conversations: 0, annotation_facts: 0, returned_annotation_facts: 0, inexact_time_facts: 0,
        truncated: false, summary_complete: true, stop_reason: null,
    },
    dimensions: [],
    label_columns: [],
    totals: { conversations: 1, turns: 1, messages: 2, total_tokens: 0, cost_usd: null },
    conversations: [],
    turns: [],
    annotations: [],
    subagents: [],
    subagent_runs: [run],
    spend: [],
} as unknown as FactsPayload

describe('the sub-agent runs table', () => {
    it('is served with its rows, a typed schema and a link to the conversation', () => {
        const table = nativeTables(payload).find((candidate) => candidate.key === 'subagent_runs')
        expect(table?.title).toBe('Sub-agent runs')
        expect(table?.rows).toEqual([run])
        expect(table?.schema).toMatchObject({
            run_id: 'string', subagent: 'string', outcome: 'string', depth: 'integer',
            failed: 'integer', cancelled: 'integer', duration_ms: 'integer', started_at: 'datetime', at: 'datetime',
        })
        expect(table?.conversationLink).toEqual({ tenantColumn: 'tenant_id', idColumn: 'conversation_id' })
    })

    it('ships a failure-rate and latency panel per sub-agent', () => {
        const panel = nativePanels(payload).find((candidate) => candidate.id === 'subagent-run-health')
        expect(panel?.table).toBe('subagent_runs')
        expect(panel?.config).toMatchObject({
            group_by: ['agent', 'subagent'],
            aggregates: { run_id: 'count', failed: 'avg', duration_ms: 'avg' },
        })
    })

    it('ships a panel splitting runs by outcome', () => {
        const panel = nativePanels(payload).find((candidate) => candidate.id === 'subagent-run-outcomes')
        expect(panel?.config).toMatchObject({ group_by: ['subagent'], split_by: ['outcome'], columns: ['run_id'] })
    })

    it('serves no run table for a host that predates it, so its panels stay dormant', () => {
        const { subagent_runs: _runs, ...older } = payload
        expect(nativeTables(older as FactsPayload).map((table) => table.key)).not.toContain('subagent_runs')
    })
})
