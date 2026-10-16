import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { CONVERSATION_POLL_MS, useConversationRefresh } from '../src/useConversationRefresh'

beforeEach(() => vi.useFakeTimers())
afterEach(() => {
    cleanup()
    vi.useRealTimers()
})

function clientAnswering(...stamps: string[]) {
    const activity = vi.fn(async (_id: string) => ({ updatedAt: stamps.length > 1 ? stamps.shift()! : stamps[0] }))
    return { client: { activity }, activity }
}

async function settle() {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(0)
    })
}

async function nextPoll() {
    await act(async () => {
        await vi.advanceTimersByTimeAsync(CONVERSATION_POLL_MS)
    })
}

it('refreshes the open conversation when someone else changed it', async () => {
    const { client } = clientAnswering('t1', 't2')
    const onRefresh = vi.fn(async () => true)
    const { result } = renderHook(() => useConversationRefresh({ client, threadId: 'c1', idle: true, onRefresh }))
    await settle()
    await nextPoll()
    expect(onRefresh).toHaveBeenCalledWith('c1')
    expect(result.current).toBe(1)
})

it('takes the baseline when a conversation opens, so an unchanged one is never refreshed', async () => {
    const { client, activity } = clientAnswering('t1')
    const onRefresh = vi.fn(async () => true)
    renderHook(() => useConversationRefresh({ client, threadId: 'c1', idle: true, onRefresh }))
    await settle()
    expect(activity).toHaveBeenCalledTimes(1)
    await nextPoll()
    await nextPoll()
    expect(onRefresh).not.toHaveBeenCalled()
})

it('adopts the change made by this tab’s own turn and still catches a later outside one', async () => {
    const { client } = clientAnswering('t1', 't2', 't2', 't3')
    const onRefresh = vi.fn(async () => true)
    const { rerender } = renderHook(
        ({ idle }) => useConversationRefresh({ client, threadId: 'c1', idle, onRefresh }),
        { initialProps: { idle: true } }
    )
    await settle()
    rerender({ idle: false })
    rerender({ idle: true })
    await settle()
    await nextPoll()
    expect(onRefresh).not.toHaveBeenCalled()
    await nextPoll()
    expect(onRefresh).toHaveBeenCalledTimes(1)
})

it('polls nothing without an open conversation', async () => {
    const { client, activity } = clientAnswering('t1')
    renderHook(() => useConversationRefresh({ client, threadId: null, idle: true, onRefresh: vi.fn() }))
    await settle()
    await nextPoll()
    expect(activity).not.toHaveBeenCalled()
})

it('adopts the change made by this tab’s own turn even when the turn ends while the tab is hidden', async () => {
    const { client } = clientAnswering('t1', 't2')
    const onRefresh = vi.fn(async () => true)
    const { rerender } = renderHook(
        ({ idle }) => useConversationRefresh({ client, threadId: 'c1', idle, onRefresh }),
        { initialProps: { idle: true } }
    )
    await settle()
    rerender({ idle: false })
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    rerender({ idle: true })
    await settle()
    visibility.mockReturnValue('visible')
    await act(async () => {
        document.dispatchEvent(new Event('visibilitychange'))
    })
    await settle()
    expect(onRefresh).not.toHaveBeenCalled()
})

it('adopts this tab’s own turn when a visibility check overtakes the adoption', async () => {
    const { client } = clientAnswering('t1', 't2')
    const onRefresh = vi.fn(async () => true)
    const { rerender } = renderHook(
        ({ idle }) => useConversationRefresh({ client, threadId: 'c1', idle, onRefresh }),
        { initialProps: { idle: true } }
    )
    await settle()
    rerender({ idle: false })
    rerender({ idle: true })
    await act(async () => {
        document.dispatchEvent(new Event('visibilitychange'))
    })
    await settle()
    expect(onRefresh).not.toHaveBeenCalled()
})
