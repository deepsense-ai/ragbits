import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '../src/store'
import type { TextItem } from '../src/reducer'

describe('ChatStore batching', () => {
    beforeEach(() => {
        vi.useFakeTimers()
    })
    afterEach(() => {
        vi.useRealTimers()
    })

    function makeStore() {
        const store = new ChatStore({ url: 'http://unused.invalid/agui' })
        let notifications = 0
        store.subscribe(() => {
            notifications += 1
        })
        return { store, count: () => notifications }
    }

    it('coalesces a burst of streamed events into one notification per flush tick', () => {
        const { store, count } = makeStore()
        store.ingest({ type: 'TEXT_MESSAGE_START', messageId: 'm1' })
        for (let i = 0; i < 200; i++) {
            store.ingest({
                type: 'TEXT_MESSAGE_CONTENT',
                messageId: 'm1',
                delta: 'x',
            })
        }
        expect(count()).toBe(0) // nothing rendered mid-burst
        vi.advanceTimersByTime(100)
        expect(count()).toBe(1) // one batch, one notification

        const text = store.getState().conversation.items[0] as TextItem
        expect(text.text).toHaveLength(200)
        expect(store.getState().log).toHaveLength(201) // raw log is not coalesced
    })

    it('keeps the state snapshot identity stable between flushes', () => {
        const { store } = makeStore()
        const before = store.getState()
        store.ingest({ type: 'TEXT_MESSAGE_START', messageId: 'm1' })
        expect(store.getState()).toBe(before) // buffered, not yet visible
        vi.advanceTimersByTime(100)
        expect(store.getState()).not.toBe(before)
        expect(store.getState()).toBe(store.getState())
    })

    it('applies local appends synchronously, after any buffered events', () => {
        const { store, count } = makeStore()
        store.ingest({ type: 'RUN_STARTED', threadId: 't1', runId: 'r1' })
        store.append([{ type: 'USER_MESSAGE', id: 'u1', content: 'hi' }])
        expect(count()).toBe(1)
        const state = store.getState()
        expect(state.conversation.threadId).toBe('t1') // buffered event flushed first
        expect(state.log.at(-1)).toMatchObject({ type: 'USER_MESSAGE' })
    })

    it('calls onAuthError when a run fails with 401, but not on other errors', async () => {
        vi.useRealTimers() // this test drives a real async run, not the fake-timer flush path
        const make = (status: number) => {
            const onAuthError = vi.fn()
            const store = new ChatStore({
                url: 'http://x/agui',
                onAuthError,
            })
            vi.stubGlobal(
                'fetch',
                vi.fn(async () => new Response(JSON.stringify({ detail: 'nope' }), { status, statusText: 'x' }))
            )
            return { store, onAuthError }
        }

        const expired = make(401)
        expired.store.sendMessage('hi')
        await vi.waitFor(() =>
            expect(expired.onAuthError).toHaveBeenCalledOnce()
        )
        // the RUN_ERROR is still recorded — onAuthError is an out-of-band signal, not a replacement
        expect(
            expired.store.getState().conversation.items.some(
                (item) => item.kind === 'error'
            )
        ).toBe(true)
        expired.store.dispose()
        vi.unstubAllGlobals()

        const other = make(500)
        other.store.sendMessage('hi')
        await vi.waitFor(() =>
            expect(
                other.store.getState().conversation.items.some(
                    (item) => item.kind === 'error'
                )
            ).toBe(true)
        )
        expect(other.onAuthError).not.toHaveBeenCalled()
        other.store.dispose()
        vi.unstubAllGlobals()
    })

    it('leaves the conversation and log intact when replay cannot fold', () => {
        const { store } = makeStore()
        store.append([{ type: 'USER_MESSAGE', id: 'keep', content: 'hello' }])
        const before = store.getState()
        expect(() => store.loadLog([null as never])).toThrow()
        expect(store.getState()).toBe(before)
        store.append([{ type: 'RUN_CANCELLED' }])
        expect(store.getState().log).toEqual([...before.log, { type: 'RUN_CANCELLED' }])
    })

    it('loadLog replaces the conversation (replay)', () => {
        const { store } = makeStore()
        store.loadLog([
            { type: 'USER_MESSAGE', id: 'u1', content: 'make a plan' },
            { type: 'RUN_STARTED', threadId: 'thread-9', runId: 'r1' },
            { type: 'TEXT_MESSAGE_CHUNK', messageId: 'm1', delta: 'ok' },
            { type: 'RUN_FINISHED' },
        ])
        const conv = store.getState().conversation
        expect(conv.threadId).toBe('thread-9')
        expect(conv.items.map((item) => item.kind)).toEqual(['user', 'text'])
        store.reset()
        expect(store.getState().conversation.items).toEqual([])
    })
})
