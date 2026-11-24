import { cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { Permissions } from '../permissions'
import { READINESS_FIXTURE } from './fixtures'
import { useInsightsStatus } from './useInsightsStatus'

const grants = (...ids: string[]): Permissions => ({ allow: ids.map((permission) => ({ permission })), deny: [] })
let calls: string[]

beforeEach(() => {
    calls = []
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        calls.push(url)
        const body = url.endsWith('/evaluations') ? { insights: READINESS_FIXTURE.modules.evaluations } : {}
        return new Response(JSON.stringify(body), { status: 200 })
    }))
})
afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

it('reads nothing until an Insights page is open, then only what the operator may read', async () => {
    const enabled = new Set(['analytics', 'evaluations'])
    const { result, rerender } = renderHook(({ active }) => useInsightsStatus('shop', { enabled, held: grants('admin:evaluations:read', 'admin:conversations:read') }, active), {
        initialProps: { active: false },
    })
    expect(calls).toEqual([])
    rerender({ active: true })
    await waitFor(() => expect(result.current.statuses.find((s) => s.feature.id === 'evaluations')?.state).toBe('unconfigured'))
    expect(calls).toEqual(['/api/agents/shop/evaluations'])
    expect(result.current.statuses.find((s) => s.feature.id === 'analytics')?.state).toBe('unauthorized')
})

it('does not read again for a fresh but equal poll answer, and does on refresh', async () => {
    const props = () => ({ enabled: new Set(['evaluations']), held: grants('admin:*') })
    const { result, rerender } = renderHook(({ ctx }) => useInsightsStatus('shop', ctx, true), { initialProps: { ctx: props() } })
    await waitFor(() => expect(result.current.pending.size).toBe(0))
    await waitFor(() => expect(calls).toHaveLength(1))
    rerender({ ctx: props() })
    rerender({ ctx: props() })
    expect(calls).toHaveLength(1)
    result.current.refresh()
    await waitFor(() => expect(calls).toHaveLength(2))
})
