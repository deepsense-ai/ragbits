import { afterEach, expect, it, vi } from 'vitest'
import { ChatStore } from '../src/store'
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
    store.sendMessage('Do both')
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    return { store, ...server }
}

const card = (store: ChatStore, id: string) =>
    store.getState().conversation.items.find(
        (item): item is ConfirmationItem => item.kind === 'confirmation' && item.confirmationId === id
    )

it('sends the answers to a run’s cards together once none is pending', async () => {
    const { store, resumes } = await storeWithCards(['a', 'b'])

    store.respondToConfirmation('a', true)

    expect(resumes()).toEqual([])
    expect(card(store, 'a')).toMatchObject({ decision: 'confirmed', queued: true })
    expect(store.getState().answersQueued).toBe(true)

    store.respondToConfirmation('b', false)
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))

    expect(resumes()).toEqual([
        [
            { interruptId: 'a', status: 'resolved', payload: { approved: true } },
            { interruptId: 'b', status: 'resolved', payload: { approved: false } },
        ],
    ])
    expect(card(store, 'a')?.queued).toBe(false)
    expect(store.getState().answersQueued).toBe(false)
    store.dispose()
})

it('skips the cards a new message moves past, and does not answer them later', async () => {
    const { store } = await storeWithCards(['old'])
    const { resumes } = serverRaising([])
    store.sendMessage('Something else')
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))

    store.respondToConfirmation('old', true)

    expect(card(store, 'old')?.decision).toBe('skipped')
    expect(resumes()).toEqual([])
    store.dispose()
})

it('approves with edited arguments, and drops them on a decline', async () => {
    const { store, resumes } = await storeWithCards(['a', 'b'])

    store.respondToConfirmation('a', true, { message: 'Edited' })
    store.respondToConfirmation('b', false, { message: 'Ignored' })
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))

    expect(resumes()[0].map((entry: { payload: unknown }) => entry.payload)).toEqual([
        { approved: true, editedArgs: { message: 'Edited' } },
        { approved: false },
    ])
    store.dispose()
})

it('does not answer a card twice', async () => {
    const { store, resumes } = await storeWithCards(['a'])
    store.respondToConfirmation('a', true)
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))

    store.respondToConfirmation('a', false)

    expect(resumes()).toHaveLength(1)
    expect(card(store, 'a')?.decision).toBe('confirmed')
    store.dispose()
})

it('refuses a new message while answers wait for the other cards', async () => {
    const { store, fetcher } = await storeWithCards(['a', 'b'])
    store.respondToConfirmation('a', true)

    expect(store.sendMessage('Never mind')).toBe(false)

    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(store.getState().answersQueued).toBe(true)
    store.dispose()
})

it('stops saying an answer waits once the batch goes out, even if that run fails', async () => {
    const { store } = await storeWithCards(['a', 'b'])
    vi.stubGlobal('fetch', vi.fn(async () => new Response('nope', { status: 500 })))
    store.respondToConfirmation('a', true)

    store.respondToConfirmation('b', true)

    expect(card(store, 'a')?.queued).toBe(false)
    expect(store.getState().answersQueued).toBe(false)
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    store.dispose()
})

it('marks an approval with edits as edited', async () => {
    const { store } = await storeWithCards(['a'])

    store.respondToConfirmation('a', true, { message: 'Edited' })

    expect(card(store, 'a')).toMatchObject({ decision: 'confirmed', edited: true })
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
    store.dispose()
})

it('shows a replayed card the next message moved past as skipped', () => {
    const conversation = foldLog([
        { type: 'USER_MESSAGE', id: 'u1', content: 'Send it' },
        { type: 'RUN_STARTED', threadId: 't', runId: 'r1' },
        { type: 'RUN_FINISHED', threadId: 't', runId: 'r1', outcome: { type: 'interrupt', interrupts: [interrupt('a')] } },
        { type: 'USER_MESSAGE', id: 'u2', content: 'Never mind' },
    ] as LogEntry[])

    const skipped = conversation.items.find((item) => item.kind === 'confirmation')
    expect(skipped).toMatchObject({ decision: 'skipped' })
    expect(conversation.status).not.toBe('awaiting-confirmation')
})
