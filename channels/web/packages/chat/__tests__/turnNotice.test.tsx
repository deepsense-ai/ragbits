/**
 * One notice for every way a turn can fail to land.
 *
 * Three outcomes look identical to a writer today — the run died mid-stream (the view is ahead of
 * the log), the turn was refused before it started (`conversation_busy`), and the turn ran but was
 * not saved (`turn_not_saved`). They need different words and different actions, and they must be
 * mutually exclusive: the divergence heuristic fires on *any* transition into `status: 'error'`,
 * which is exactly what a dropped turn produces, so ordering the checks is the mechanism that keeps
 * a drop from presenting as a transport error.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { TurnNotice, useTurnNotice } from '../src/components/TurnNotice'
import { ChatWidget } from '../src/ChatWidget'

const harnessStores: ChatStore[] = []

afterEach(() => {
    cleanup()
    harnessStores.splice(0).forEach((store) => store.dispose())
    vi.unstubAllGlobals()
})

const DIVERGED = /connection dropped mid-reply/i
const REFUSED = /wasn't sent/i
const DROPPED = /wasn't saved/i
const RELOAD_BUTTON = /reload conversation/i
const RESTORE_BUTTON = /restore it/i
const BACK_IN_COMPOSER = /back in the composer/i
const DISMISS_BUTTON = /dismiss/i

function newStore(): ChatStore {
    // These harness tests deliver their own wire events. A real request can fail later and
    // overwrite the refusal under test with a transport error; keep it pending until teardown.
    vi.stubGlobal('fetch', vi.fn((_url: string, init: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
            init.signal?.addEventListener('abort', () =>
                reject(new DOMException('Aborted', 'AbortError')))
        })
    ))
    const store = new ChatStore({ url: 'http://test.local/agui' })
    harnessStores.push(store)
    return store
}

/** The wire frames of one complete, successful turn. */
const COMPLETED_TURN = [
    { type: 'RUN_STARTED', threadId: 'conv-1', runId: 'run-1' },
    { type: 'TEXT_MESSAGE_START', messageId: 'm1' },
    { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'a reply nobody will keep' },
    { type: 'TEXT_MESSAGE_END', messageId: 'm1' },
    { type: 'RUN_FINISHED', threadId: 'conv-1', runId: 'run-1' },
] as const

/** Exactly how ChatWidget wires the pair: the shell watches, the banner renders. */
function Harness({
    store,
    conversationId,
    onReload = async () => true,
    onRestore = () => {},
    suppressed,
}: {
    store: ChatStore
    conversationId: string | null
    onReload?: (id: string) => Promise<boolean>
    onRestore?: () => void
    suppressed?: boolean
}) {
    const { notice, dismiss } = useTurnNotice(store, conversationId)
    return (
        <TurnNotice
            notice={notice}
            onReload={onReload}
            onRestore={onRestore}
            onDismiss={dismiss}
            suppressed={suppressed}
        />
    )
}

describe('TurnNotice — the run died mid-stream', () => {
    it('offers a reload when a run errors here', async () => {
        const store = newStore()
        const onReload = vi.fn(async () => true)
        render(<Harness store={store} conversationId="conv-1" onReload={onReload} />)
        expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()

        act(() => store.append([{ type: 'RUN_ERROR', message: 'network error' }]))
        expect(await screen.findByText(DIVERGED)).toBeInTheDocument()

        fireEvent.click(screen.getByRole('button', { name: RELOAD_BUTTON }))
        await waitFor(() => expect(onReload).toHaveBeenCalledWith('conv-1'))
    })

    it('says nothing about a conversation past its context limit, which the server saved', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)
        act(() =>
            store.append([
                { type: 'RUN_ERROR', message: 'This conversation is too long.', code: 'context_limit' },
            ])
        )
        await waitFor(() => expect(store.getState().conversation.status).toBe('error'))
        expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
    })

    it('renders nothing when suppressed', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" suppressed />)
        act(() => store.append([{ type: 'RUN_ERROR', message: 'network error' }]))
        await waitFor(() => expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument())
    })

    it('stays up when the reload itself fails, so the click can be retried', async () => {
        const store = newStore()
        // The caller surfaces the reason (auth banner / notice) and reports the miss here.
        const onReload = vi.fn(async () => false)
        render(
            <Harness
                store={store}
                conversationId="conv-1"
                onReload={onReload}
            />
        )
        act(() => store.append([{ type: 'RUN_ERROR', message: 'network error' }]))

        fireEvent.click(await screen.findByRole('button', { name: RELOAD_BUTTON }))
        await waitFor(() => expect(onReload).toHaveBeenCalledTimes(1))

        const button = await screen.findByRole('button', { name: RELOAD_BUTTON })
        expect(button).toBeEnabled()
        fireEvent.click(button)
        await waitFor(() => expect(onReload).toHaveBeenCalledTimes(2))
    })

    it('says nothing about an error that was already in the loaded server log', async () => {
        const store = newStore()
        // A conversation whose last recorded turn ended in an error opens with status 'error' —
        // it is in sync by definition, so prompting a reload would just nag.
        store.loadLog([
            { type: 'RUN_STARTED', threadId: 'conv-1', runId: 'run-1' },
            { type: 'RUN_ERROR', message: 'the model provider timed out' },
        ])
        render(
            <Harness
                store={store}
                conversationId="conv-1"
                onReload={vi.fn(async () => true)}
            />
        )
        await act(async () => {})
        expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
    })

    it('says nothing before the server has named the conversation', async () => {
        // A run that died before its first frame left no server-side turn to diverge from.
        const store = newStore()
        render(
            <Harness
                store={store}
                conversationId={null}
                onReload={vi.fn(async () => true)}
            />
        )
        act(() => store.append([{ type: 'RUN_ERROR', message: 'network error' }]))
        await act(async () => {})
        expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
    })

    it('defers to the auth banner when a rejected token owns the failure', async () => {
        const store = newStore()
        render(
            <Harness
                store={store}
                conversationId="conv-1"
                onReload={vi.fn(async () => true)}
                suppressed
            />
        )
        act(() => store.append([{ type: 'RUN_ERROR', message: 'HTTP 401' }]))
        await act(async () => {})
        expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
    })

    it('clears itself once the user sends again', async () => {
        const store = newStore()
        render(
            <Harness
                store={store}
                conversationId="conv-1"
                onReload={vi.fn(async () => true)}
            />
        )
        act(() => store.append([{ type: 'RUN_ERROR', message: 'network error' }]))
        expect(await screen.findByText(DIVERGED)).toBeInTheDocument()

        act(() =>
            store.append([{ type: 'RUN_STARTED', threadId: 'conv-1', runId: 'run-2' }])
        )
        await waitFor(() =>
            expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
        )
    })
})

describe('TurnNotice — the turn was refused before it started', () => {
    it('says the message was not sent, and offers no reload', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)

        act(() => {
            store.sendMessage('hi')
            store.append([
                { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
            ])
        })

        expect(await screen.findByText(REFUSED)).toBeInTheDocument()
        // Reloading would show the writer exactly what they already see — the turn never happened.
        expect(screen.queryByRole('button', { name: RELOAD_BUTTON })).not.toBeInTheDocument()
        expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
    })

    it('offers to restore a held draft, then says where the text went', async () => {
        const store = newStore()
        const onRestore = vi.fn()
        render(<Harness store={store} conversationId="conv-1" onRestore={onRestore} />)

        act(() => {
            store.sendMessage('hi')
            store.append([
                { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
            ])
        })
        fireEvent.click(await screen.findByRole('button', { name: RESTORE_BUTTON }))
        expect(onRestore).toHaveBeenCalled()

        // `taken` picks the copy, it does not hide the notice. Hiding on `taken` would make this
        // wording unreachable: on the common path the composer is empty, so the draft is restored
        // and marked taken in the same tick the notice would first render.
        act(() => store.markRefusedDraftTaken())
        expect(await screen.findByText(BACK_IN_COMPOSER)).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: RESTORE_BUTTON })).not.toBeInTheDocument()
    })

    it('says where the text went even when it was restored before the notice first painted', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)

        // The common path: an empty composer takes the draft immediately, so `taken` is already
        // true by the time anything renders.
        act(() => {
            store.sendMessage('hi')
            store.append([
                { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
            ])
            store.markRefusedDraftTaken()
        })

        expect(await screen.findByText(BACK_IN_COMPOSER)).toBeInTheDocument()
    })

    it('can be dismissed, which is the only exit a refusal has', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)
        act(() => {
            store.sendMessage('hi')
            store.append([
                { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
            ])
            store.markRefusedDraftTaken()
        })
        await screen.findByText(BACK_IN_COMPOSER)

        // The code only clears when the next run starts, so a writer who takes their text and then
        // sends nothing would otherwise keep this banner forever.
        fireEvent.click(screen.getByRole('button', { name: DISMISS_BUTTON }))

        await waitFor(() => expect(screen.queryByText(REFUSED)).not.toBeInTheDocument())
    })

    it('claims nothing about the composer when there was no draft to return', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)

        // No sendMessage: nothing was retracted, so there is no draft anywhere.
        act(() =>
            store.append([
                { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
            ])
        )

        expect(await screen.findByText(REFUSED)).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: RESTORE_BUTTON })).not.toBeInTheDocument()
    })
})

describe('TurnNotice — the turn ran but was not saved', () => {
    it('does not present a dropped turn as a transport divergence', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)

        act(() => {
            store.append([...COMPLETED_TURN])
            store.append([
                { type: 'RUN_ERROR', message: "this turn wasn't saved", code: 'turn_not_saved' },
            ])
        })

        // A finished run followed by an error is precisely the divergence heuristic's trigger.
        // Matching the code first is what keeps the two apart.
        expect(await screen.findByText(DROPPED)).toBeInTheDocument()
        expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
    })

    it('offers a reload, because the conversation itself has changed underneath', async () => {
        const store = newStore()
        const onReload = vi.fn(async () => true)
        render(<Harness store={store} conversationId="conv-1" onReload={onReload} />)

        act(() => {
            store.append([...COMPLETED_TURN])
            store.append([
                { type: 'RUN_ERROR', message: "this turn wasn't saved", code: 'turn_not_saved' },
            ])
        })

        fireEvent.click(await screen.findByRole('button', { name: RELOAD_BUTTON }))
        await waitFor(() => expect(onReload).toHaveBeenCalledWith('conv-1'))
    })

    it('can be dismissed when the reload it offers cannot succeed', async () => {
        // The writer this strands has the fewest options of anyone: a revoked grantee gets 403 on
        // the reload and cannot send a turn either, and `errorCode` clears only on RUN_STARTED. So
        // the alert's own exit is the only one, exactly as for a refusal.
        const store = newStore()
        const onReload = vi.fn(async () => false)
        render(<Harness store={store} conversationId="conv-1" onReload={onReload} />)

        act(() => {
            store.append([...COMPLETED_TURN])
            store.append([
                { type: 'RUN_ERROR', message: "this turn wasn't saved", code: 'turn_not_saved' },
            ])
        })

        fireEvent.click(await screen.findByRole('button', { name: RELOAD_BUTTON }))
        await waitFor(() => expect(onReload).toHaveBeenCalledWith('conv-1'))
        expect(screen.getByText(DROPPED)).toBeInTheDocument() // the failed reload leaves it up

        fireEvent.click(screen.getByRole('button', { name: DISMISS_BUTTON }))
        await waitFor(() => expect(screen.queryByText(DROPPED)).not.toBeInTheDocument())
    })

    it('speaks with the urgency of something already read', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)
        act(() => {
            store.append([...COMPLETED_TURN])
            store.append([
                { type: 'RUN_ERROR', message: "this turn wasn't saved", code: 'turn_not_saved' },
            ])
        })
        // The reply completed and is on screen being read; a passive `status` role would let the
        // reader finish a transcript that no longer exists server-side.
        expect(await screen.findByRole('alert')).toHaveTextContent(DROPPED)
    })
})

describe('TurnNotice — the previous turn was not saved', () => {
    const NOT_SAVED = { type: 'CUSTOM', name: 'ragbits.turn_not_saved', value: { message: 'Your previous reply was not saved.' } } as const

    it('says so while this turn runs on, without an error or a retraction', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)
        act(() => store.sendMessage('hello'))
        act(() => store.append([COMPLETED_TURN[0], NOT_SAVED]))

        expect(await screen.findByRole('status')).toHaveTextContent('Your previous reply was not saved.')
        expect(screen.queryByRole('button', { name: RELOAD_BUTTON })).not.toBeInTheDocument()
        expect(store.getState().conversation).toMatchObject({ status: 'running', error: null })
        expect(store.getState().conversation.items.map((item) => item.kind)).toEqual(['user'])
    })

    it('can be dismissed, and stays dismissed as the turn finishes', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)
        act(() => store.append([COMPLETED_TURN[0], NOT_SAVED]))
        fireEvent.click(await screen.findByRole('button', { name: DISMISS_BUTTON }))
        act(() => store.append([...COMPLETED_TURN.slice(1)]))
        await act(async () => {})
        expect(screen.queryByRole('status')).not.toBeInTheDocument()
    })

    it('says nothing about a note already in the loaded log', async () => {
        const store = newStore()
        store.loadLog([COMPLETED_TURN[0], NOT_SAVED, ...COMPLETED_TURN.slice(1)])
        render(<Harness store={store} conversationId="conv-1" />)
        await act(async () => {})
        expect(screen.queryByRole('status')).not.toBeInTheDocument()
    })
})

describe('TurnNotice — only one notice at a time', () => {
    it('shows the refusal alone, not alongside the divergence banner', async () => {
        const store = newStore()
        render(<Harness store={store} conversationId="conv-1" />)
        act(() => {
            store.sendMessage('hi')
            store.append([
                { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
            ])
        })
        await screen.findByText(REFUSED)
        expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
        expect(screen.queryByText(DROPPED)).not.toBeInTheDocument()
    })
})

// --- the wiring, end to end through the widget ---------------------------------------------

interface FakeResponse {
    ok: boolean
    status: number
    statusText: string
    json: () => Promise<unknown>
    clone: () => Response
    body?: { getReader: () => { read: () => Promise<{ done: boolean; value?: Uint8Array }> } }
}

function jsonResponse(body: unknown, status = 200): FakeResponse {
    return {
        ok: status >= 200 && status < 300,
        status,
        statusText: 'test',
        json: async () => body,
        clone: () => new Response(JSON.stringify(body), { status }),
    }
}

/** An SSE body that delivers `events`, then dies mid-stream like a dropped connection. */
function droppedStream(events: unknown[]): FakeResponse {
    const encoder = new TextEncoder()
    let index = 0
    return {
        ...jsonResponse({}),
        body: {
            getReader: () => ({
                read: async () => {
                    if (index < events.length) {
                        const frame = `data: ${JSON.stringify(events[index++])}\n\n`
                        return { done: false, value: encoder.encode(frame) }
                    }
                    throw new TypeError('Failed to fetch')
                },
            }),
        },
    }
}

/** An SSE body that delivers `events` and then ends cleanly — a refusal, not a lost connection. */
function closedStream(events: unknown[]): FakeResponse {
    const encoder = new TextEncoder()
    let index = 0
    return {
        ...jsonResponse({}),
        body: {
            getReader: () => ({
                read: async () => {
                    if (index < events.length) {
                        const frame = `data: ${JSON.stringify(events[index++])}\n\n`
                        return { done: false, value: encoder.encode(frame) }
                    }
                    return { done: true }
                },
            }),
        },
    }
}

const STREAMED_THEN_LOST = 'text the server never got to persist'
const WHAT_THE_SERVER_KEPT = 'only this much survived'

/**
 * Assert some text is on screen without ever holding on to the node.
 *
 * Assistant text is typewriter-revealed (`useSmoothText`) and re-keyed when the run finalizes, so an
 * element captured by `findByText` is routinely detached by the very next commit — asserting against
 * the handle then fails on markup that is plainly there. Re-reading the document each poll is the
 * only stable form.
 */
function showsText(needle: string): Promise<void> {
    return waitFor(() => expect(document.body.textContent).toContain(needle))
}

describe('ChatWidget — the notice is wired to the conversation-open path', () => {
    it('reloads from the server on click, and surfaces a reload that fails', async () => {
        let history: () => FakeResponse = () => jsonResponse({}, 500)
        let threadId: string
        const fetchMock = vi.fn(async (input: unknown, init?: RequestInit) => {
            const url = String(input)
            if (url.endsWith('/api/config')) return jsonResponse({})
            if (url.endsWith('/agui')) {
                const inputIds = JSON.parse(String(init?.body))
                threadId = inputIds.threadId
                return droppedStream([
                    { type: 'RUN_STARTED', threadId, runId: inputIds.runId },
                    { type: 'TEXT_MESSAGE_START', messageId: 'm1', role: 'assistant' },
                    {
                        type: 'TEXT_MESSAGE_CONTENT',
                        messageId: 'm1',
                        delta: STREAMED_THEN_LOST,
                    },
                ])
            }
            if (url.includes(`/api/conversations/replay?conversation_id=${threadId}`)) return history()
            return jsonResponse({}, 404)
        })
        vi.stubGlobal('fetch', fetchMock)
        // jsdom implements no layout, so the widget's scroll-follow has nothing to call.
        Element.prototype.scrollTo = () => {}

        render(<ChatWidget url="http://test.local/agui" variant="embedded" />)

        const composer = await screen.findByLabelText('Message the agent')
        fireEvent.change(composer, { target: { value: 'hello' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send' }))

        // The blip: partial text on screen, and the prompt that says it may not be the truth.
        await showsText(STREAMED_THEN_LOST)
        expect(await screen.findByText(DIVERGED)).toBeInTheDocument()

        // A reload that fails routes through the same notice the sidebar's open path uses.
        fireEvent.click(screen.getByRole('button', { name: RELOAD_BUTTON }))
        expect(await screen.findByText(/HTTP 500/)).toBeInTheDocument()
        expect(screen.getByText(DIVERGED)).toBeInTheDocument()

        // A reload that lands replaces the conversation with the server's shorter log.
        history = () =>
            jsonResponse({
                turns: [
                    {
                        user: { message_id: 'u1', content: 'hello' },
                        events: [
                            { type: 'TEXT_MESSAGE_START', messageId: 'm1', role: 'assistant' },
                            {
                                type: 'TEXT_MESSAGE_CONTENT',
                                messageId: 'm1',
                                delta: WHAT_THE_SERVER_KEPT,
                            },
                            { type: 'TEXT_MESSAGE_END', messageId: 'm1' },
                        ],
                    },
                ],
                feedback: {},
                owned: true,
            })
        fireEvent.click(screen.getByRole('button', { name: RELOAD_BUTTON }))

        await showsText(WHAT_THE_SERVER_KEPT)
        await waitFor(() =>
            expect(screen.queryByText(DIVERGED)).not.toBeInTheDocument()
        )
        expect(document.body.textContent).not.toContain(STREAMED_THEN_LOST)
    })
})

describe('ChatWidget — a refused turn keeps the writer their text', () => {
    it('keeps the typed text when the conversation is busy, and says so', async () => {
        const fetchMock = vi.fn(async (input: unknown) => {
            const url = String(input)
            if (url.endsWith('/api/config')) return jsonResponse({})
            if (url.endsWith('/agui')) {
                // The whole response: one refusal frame, no RUN_STARTED. The turn never began.
                return closedStream([
                    {
                        type: 'RUN_ERROR',
                        message: 'someone else is replying in this conversation',
                        code: 'conversation_busy',
                    },
                ])
            }
            return jsonResponse({}, 404)
        })
        vi.stubGlobal('fetch', fetchMock)
        Element.prototype.scrollTo = () => {}

        render(<ChatWidget url="http://test.local/agui" variant="embedded" />)

        const composer = (await screen.findByLabelText(
            'Message the agent'
        )) as HTMLTextAreaElement
        fireEvent.change(composer, { target: { value: 'hello' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send' }))

        // What the writer must never see: a message sitting in the transcript as if it were sent.
        await showsText("your message wasn't sent")
        await waitFor(() =>
            expect(
                (screen.getByLabelText('Message the agent') as HTMLTextAreaElement).value
            ).toBe('hello')
        )
        expect(await screen.findByText(/back in the composer/i)).toBeInTheDocument()

        // And the generic run-error block does not also fire — one event, one rendering.
        expect(document.body.textContent).not.toContain('conversation_busy')
        expect(screen.queryByRole('button', { name: RELOAD_BUTTON })).not.toBeInTheDocument()
    })
})
