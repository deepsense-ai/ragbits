import { act, renderHook, waitFor } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { useConversationController } from '../src/useConversationController'

it('reads the latest host callback without replacing the current conversation', async () => {
    const first = vi.fn(() => ({ timezone: 'Europe/Warsaw' }))
    const second = vi.fn(() => { throw new Error('new callback') })
    const { result, rerender, unmount } = renderHook(({ getForwardedProps }) => useConversationController({
        url: '/agui', baseUrl: '', variant: 'full', hostPlugins: [], getForwardedProps,
    }), { initialProps: { getForwardedProps: first } })
    await waitFor(() => expect(result.current).not.toBeNull())
    const original = result.current!.state.store
    rerender({ getForwardedProps: second })
    expect(result.current!.state.store).toBe(original)
    expect(() => original.sendMessage('Hello')).toThrow('new callback')
    expect(first).not.toHaveBeenCalled()
    act(() => result.current!.controller.newConversation())
    expect(result.current!.state.store).not.toBe(original)
    expect(() => result.current!.state.store.respondToConfirmation('id', true)).toThrow('new callback')
    expect(second.mock.calls).toEqual([[{ resume: false }], [{ resume: true }]])
    unmount()
})
