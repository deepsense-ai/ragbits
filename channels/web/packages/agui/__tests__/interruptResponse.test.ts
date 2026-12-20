import { afterEach, expect, it, vi } from 'vitest'
import { ChatStore } from '../src/store'
import { interruptResponseOf, resumePayloadOf, type InterruptResponse } from '../src'
import { foldLog, type ConfirmationItem, type LogEntry } from '../src/reducer'

afterEach(() => vi.unstubAllGlobals())

const interrupt = (id: string) => ({ id, reason: 'tool_call', toolCallId: id, metadata: { tool_name: 'send' } })

/** A server whose first run raises `ids` as confirmation cards; every later run just finishes. */
function serverRaising(ids: string[]) {
    let runs = 0
    const fetcher = vi.fn(async (_url: unknown, options?: RequestInit) => {
        const input = JSON.parse(options!.body as string)
        const outcome = runs++ === 0 && ids.length ? { outcome: { type: 'interrupt', interrupts: ids.map(interrupt) } } : {}
        const events = [
            { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId },
            { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId, ...outcome },
        ]
        return new Response(events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''), {
            headers: { 'Content-Type': 'text/event-stream' },
        })
    })
    vi.stubGlobal('fetch', fetcher)
    const resumes = () =>
        fetcher.mock.calls.map(([, options]) => JSON.parse(options!.body as string).resume).filter(Boolean)
    return { fetcher, resumes }
}

async function storeWithCards(ids: string[]) {
    const server = serverRaising(ids)
    const store = new ChatStore({ url: '/agui' })
    store.sendMessage('Do them all')
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    return { store, ...server }
}

const card = (store: ChatStore, id: string) =>
    store.getState().conversation.items.find(
        (item): item is ConfirmationItem => item.kind === 'confirmation' && item.confirmationId === id
    )

const responses = (log: readonly LogEntry[]) => log.filter((entry) => entry.type === 'CONFIRMATION_RESPONSE')

it('maps every response kind to the resume payload the positional form sends', () => {
    expect(resumePayloadOf({ kind: 'approve' })).toEqual({ approved: true })
    expect(resumePayloadOf({ kind: 'reject' })).toEqual({ approved: false })
    expect(resumePayloadOf({ kind: 'approveEdited', editedArgs: { to: 'x' } })).toEqual({
        approved: true,
        editedArgs: { to: 'x' },
    })
    expect(resumePayloadOf({ kind: 'answer', answer: { airport: 'WAW' } })).toEqual({ airport: 'WAW' })
})

it('converts positional arguments the way the store always read them', () => {
    expect(interruptResponseOf(true)).toEqual({ kind: 'approve' })
    expect(interruptResponseOf(false)).toEqual({ kind: 'reject' })
    expect(interruptResponseOf(true, { to: 'x' })).toEqual({ kind: 'approveEdited', editedArgs: { to: 'x' } })
    // Edits only count on an approval; an answer wins over `confirmed`.
    expect(interruptResponseOf(false, { to: 'x' })).toEqual({ kind: 'reject' })
    expect(interruptResponseOf(false, undefined, { a: 1 })).toEqual({ kind: 'answer', answer: { a: 1 } })
    expect(interruptResponseOf(true, { to: 'x' }, { a: 1 })).toEqual({ kind: 'answer', answer: { a: 1 } })
})

it('batches typed answers into one resume with the same wire payloads', async () => {
    const { store, resumes } = await storeWithCards(['a', 'b', 'c', 'd'])

    store.respondToConfirmation('a', { kind: 'approve' })
    store.respondToConfirmation('b', { kind: 'reject' })
    store.respondToConfirmation('c', { kind: 'approveEdited', editedArgs: { message: 'Edited' } })
    expect(resumes()).toEqual([])
    expect(store.getState().answersQueued).toBe(true)

    store.respondToConfirmation('d', { kind: 'answer', answer: { airport: 'KRK' } })
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))

    expect(resumes()).toEqual([
        [
            { interruptId: 'a', status: 'resolved', payload: { approved: true } },
            { interruptId: 'b', status: 'resolved', payload: { approved: false } },
            { interruptId: 'c', status: 'resolved', payload: { approved: true, editedArgs: { message: 'Edited' } } },
            { interruptId: 'd', status: 'resolved', payload: { airport: 'KRK' } },
        ],
    ])
    expect(card(store, 'a')?.decision).toBe('confirmed')
    expect(card(store, 'b')?.decision).toBe('declined')
    expect(card(store, 'c')).toMatchObject({ decision: 'confirmed', edited: true })
    expect(card(store, 'd')).toMatchObject({ decision: 'answered', answer: { airport: 'KRK' } })
    store.dispose()
})

it('records the same log entries for typed and positional calls, so replay folds alike', async () => {
    const typed = await storeWithCards(['a', 'b', 'c'])
    typed.store.respondToConfirmation('a', { kind: 'approve' })
    typed.store.respondToConfirmation('b', { kind: 'approveEdited', editedArgs: { n: 1 } })
    typed.store.respondToConfirmation('c', { kind: 'reject' })
    await vi.waitFor(() => expect(typed.store.getState().connection).toBe('idle'))

    const positional = await storeWithCards(['a', 'b', 'c'])
    positional.store.respondToConfirmation('a', true)
    positional.store.respondToConfirmation('b', true, { n: 1 })
    positional.store.respondToConfirmation('c', false)
    await vi.waitFor(() => expect(positional.store.getState().connection).toBe('idle'))

    const typedLog = typed.store.getState().log
    expect(responses(typedLog)).toEqual(responses(positional.store.getState().log))
    expect(typed.resumes()).toEqual(positional.resumes())
    const replayed = foldLog(typedLog).items.filter((item) => item.kind === 'confirmation')
    expect(replayed.map((item) => (item as ConfirmationItem).decision)).toEqual(['confirmed', 'confirmed', 'declined'])
    typed.store.dispose()
    positional.store.dispose()
})

it('rejects a malformed response before changing any state', async () => {
    const { store, resumes } = await storeWithCards(['a'])
    const before = store.getState().log.length

    expect(() => store.respondToConfirmation('a', { kind: 'maybe' } as unknown as InterruptResponse)).toThrow(TypeError)
    expect(() =>
        store.respondToConfirmation('a', { kind: 'approveEdited' } as unknown as InterruptResponse)
    ).toThrow(TypeError)
    expect(() => store.respondToConfirmation('a', { kind: 'answer' } as unknown as InterruptResponse)).toThrow(TypeError)

    expect(store.getState().log).toHaveLength(before)
    expect(card(store, 'a')?.decision).toBe('pending')
    expect(resumes()).toEqual([])
    store.dispose()
})
