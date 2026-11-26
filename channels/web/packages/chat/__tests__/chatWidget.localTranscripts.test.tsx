import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { IDBFactory } from 'fake-indexeddb'
import { afterEach, expect, it, vi } from 'vitest'
import { replayEntries, type ReplayTurn } from '@ragbits/agui'
import { ChatWidget } from '../src/ChatWidget'
import { ANONYMOUS_TRANSCRIPT_USER, indexedDbTranscripts } from '../src/localTranscripts'

Element.prototype.scrollTo = () => {}

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'content-type': 'application/json' },
})

/** An IndexedDB whose open never answers: enough to see whether the widget reaches for it. */
function stubIndexedDb() {
    const open = vi.fn(() => ({}))
    vi.stubGlobal('indexedDB', { open })
    return open
}

function serve(config: unknown, user?: string, turns: ReplayTurn[] = [], conversations: unknown[] = []) {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
        if (url.endsWith('/api/config')) return json(config)
        if (url.endsWith('/api/auth/user')) return user ? json({ user_id: user }) : json({}, 401)
        if (url.includes('/api/conversations/replay')) return json({ turns })
        return json({ conversations })
    }))
}

/** A viewport wide enough for the rail, and the reader's preference to have it open. */
function openRail() {
    const stored = new Map([['agui.sidebar', '1']])
    vi.stubGlobal('localStorage', {
        getItem: (key: string) => stored.get(key) ?? null,
        setItem: (key: string, value: string) => stored.set(key, value),
        removeItem: (key: string) => stored.delete(key),
    })
    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: true, addEventListener: () => {}, removeEventListener: () => {} })))
}

function turnSaying(text: string): ReplayTurn {
    return {
        user: { message_id: 'user-1', content: 'Who is it?' },
        events: [
            { type: 'RUN_STARTED', threadId: 'c1', runId: 'run-1' },
            { type: 'TEXT_MESSAGE_START', messageId: 'reply-1', role: 'assistant' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'reply-1', delta: text },
            { type: 'TEXT_MESSAGE_END', messageId: 'reply-1' },
            { type: 'RUN_FINISHED', threadId: 'c1', runId: 'run-1' },
        ],
    }
}

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

it('never touches IndexedDB unless the host turns local transcripts on', async () => {
    const open = stubIndexedDb()
    serve({})
    render(<ChatWidget url="/agui" />)
    await screen.findByLabelText('Message the agent')
    expect(open).not.toHaveBeenCalled()
})

it('keeps transcripts for the one anonymous user when the server signs nobody in', async () => {
    const open = stubIndexedDb()
    serve({})
    render(<ChatWidget url="/agui" localTranscripts />)
    await waitFor(() => expect(open).toHaveBeenCalledWith(expect.stringMatching(/^ragbits-transcripts/), 1))
})

it.each(['full', 'embedded'] as const)('shows the kept turn of a conversation the host route opens, with sign-in off (%s)', async (variant) => {
    const factory = new IDBFactory()
    const entries = replayEntries([turnSaying('It is Alice')])
    await indexedDbTranscripts('', factory)!.putTurn(
        ANONYMOUS_TRANSCRIPT_USER, 'c1', 'run-1', { entries, bytes: 1 }, Date.now()
    )
    vi.stubGlobal('indexedDB', factory)
    serve({}, undefined, [turnSaying('It is ⟦REDACTED⟧')])

    render(<ChatWidget url="/agui" variant={variant} conversationId="c1" localTranscripts />)

    expect(await screen.findByText('It is Alice')).toBeInTheDocument()
    expect(screen.queryByText('It is ⟦REDACTED⟧')).toBeNull()
})

it('keeps transcripts for the user the sign-in gate admits', async () => {
    const open = stubIndexedDb()
    serve({ authentication: { enabled: true, providers: [{ name: 'password', display_name: 'password', kind: 'credentials' }] } }, 'alice')
    render(<ChatWidget url="/agui" localTranscripts />)
    await screen.findByLabelText('Message the agent')
    await waitFor(() => expect(open).toHaveBeenCalled())
})

it('keeps none for an embedded widget the host authenticates with a token', async () => {
    const open = stubIndexedDb()
    serve({})
    render(<ChatWidget url="/agui" variant="embedded" token="host-token" localTranscripts />)
    await screen.findByLabelText('Message the agent')
    expect(open).not.toHaveBeenCalled()
})

it.each([true, false])('lists a conversation under the title this browser kept, only with local transcripts on (%s)', async (on) => {
    const factory = new IDBFactory()
    await indexedDbTranscripts('', factory)!.putTitle(ANONYMOUS_TRANSCRIPT_USER, 'c1', 'Note on Roche Contract', Date.now())
    vi.stubGlobal('indexedDB', factory)
    openRail()
    serve({}, undefined, [], [
        { conversation_id: 'c1', title: 'Note on [client data] Contract', owned: true },
        { conversation_id: 'c2', title: 'Another device', owned: true },
    ])

    render(<ChatWidget url="/agui" localTranscripts={on} />)

    const shown = on ? 'Note on Roche Contract' : 'Note on [client data] Contract'
    const row = await screen.findByTitle(shown)
    expect(row).toHaveTextContent(shown)
    expect(screen.getByTitle('Another device')).toBeInTheDocument()
    expect(screen.queryByText(on ? 'Note on [client data] Contract' : 'Note on Roche Contract')).toBeNull()
})
