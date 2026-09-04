/**
 * The recovery affordance for a run that died mid-stream.
 *
 * A transport error leaves the client holding deltas the server never persisted
 * (cancel-on-disconnect, ADR 0013). These cover the three things that matters:
 * the prompt only appears for a divergence that happened *here*, the click reuses the widget's
 * one refetch-and-rebuild path, and a reload that itself fails says so instead of vanishing.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ReloadPrompt, useReloadPrompt } from '../src/components/ReloadPrompt'
import { ChatWidget } from '../src/ChatWidget'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

const PROMPT = /connection dropped mid-reply/i
const RELOAD_BUTTON = /reload conversation/i

function newStore(): ChatStore {
    return new ChatStore({ url: 'http://test.local/agui' })
}

/** Exactly how ChatWidget wires the pair: the shell watches, the banner renders. */
function Harness({
    store,
    conversationId,
    onReload,
    suppressed,
}: {
    store: ChatStore
    conversationId: string | null
    onReload: (id: string) => Promise<boolean>
    suppressed?: boolean
}) {
    const promptFor = useReloadPrompt(store, conversationId)
    return (
        <ReloadPrompt
            conversationId={promptFor}
            onReload={onReload}
            suppressed={suppressed}
        />
    )
}

describe('ReloadPrompt — offering to reconcile a diverged conversation', () => {
    it('appears when a run errors here, and reloads the conversation on click', async () => {
        const store = newStore()
        const onReload = vi.fn(async () => true)
        render(
            <Harness
                store={store}
                conversationId="conv-1"
                onReload={onReload}
            />
        )
        expect(screen.queryByText(PROMPT)).not.toBeInTheDocument()

        act(() => store.append([{ type: 'RUN_ERROR', message: 'network error' }]))
        expect(await screen.findByText(PROMPT)).toBeInTheDocument()

        fireEvent.click(screen.getByRole('button', { name: RELOAD_BUTTON }))
        await waitFor(() => expect(onReload).toHaveBeenCalledWith('conv-1'))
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
        expect(screen.queryByText(PROMPT)).not.toBeInTheDocument()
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
        expect(screen.queryByText(PROMPT)).not.toBeInTheDocument()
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
        expect(screen.queryByText(PROMPT)).not.toBeInTheDocument()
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
        expect(await screen.findByText(PROMPT)).toBeInTheDocument()

        act(() =>
            store.append([{ type: 'RUN_STARTED', threadId: 'conv-1', runId: 'run-2' }])
        )
        await waitFor(() =>
            expect(screen.queryByText(PROMPT)).not.toBeInTheDocument()
        )
    })
})

// --- the wiring, end to end through the widget ---------------------------------------------

interface FakeResponse {
    ok: boolean
    status: number
    statusText: string
    json: () => Promise<unknown>
    body?: { getReader: () => { read: () => Promise<{ done: boolean; value?: Uint8Array }> } }
}

function jsonResponse(body: unknown, status = 200): FakeResponse {
    return {
        ok: status >= 200 && status < 300,
        status,
        statusText: 'test',
        json: async () => body,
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

describe('ChatWidget — the reload prompt is wired to the conversation-open path', () => {
    it('reloads from the server on click, and surfaces a reload that fails', async () => {
        let history: () => FakeResponse = () => jsonResponse({}, 500)
        const fetchMock = vi.fn(async (input: unknown) => {
            const url = String(input)
            if (url.endsWith('/api/config')) return jsonResponse({})
            if (url.endsWith('/agui')) {
                return droppedStream([
                    { type: 'RUN_STARTED', threadId: 'conv-1', runId: 'run-1' },
                    { type: 'TEXT_MESSAGE_START', messageId: 'm1', role: 'assistant' },
                    {
                        type: 'TEXT_MESSAGE_CONTENT',
                        messageId: 'm1',
                        delta: STREAMED_THEN_LOST,
                    },
                ])
            }
            if (url.includes('/api/conversations/replay?conversation_id=conv-1')) return history()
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
        expect(await screen.findByText(PROMPT)).toBeInTheDocument()

        // A reload that fails routes through the same notice the sidebar's open path uses.
        fireEvent.click(screen.getByRole('button', { name: RELOAD_BUTTON }))
        expect(await screen.findByText(/HTTP 500/)).toBeInTheDocument()
        expect(screen.getByText(PROMPT)).toBeInTheDocument()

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
            expect(screen.queryByText(PROMPT)).not.toBeInTheDocument()
        )
        expect(document.body.textContent).not.toContain(STREAMED_THEN_LOST)
    })
})
