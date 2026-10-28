import { IDBFactory } from 'fake-indexeddb'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HistoryClient, replayEntries, type ConversationReplay, type LogEntry, type ReplayTurn, type TextItem } from '@ragbits/agui'
import { ConversationController } from '../src/conversationController'
import {
    KeptTitlesHistoryClient,
    LocalTranscripts,
    indexedDbTranscripts,
    liveTurn,
    mergeReplay,
    transcriptsDbName,
    type StoredConversation,
    type StoredTurn,
    type TranscriptMeta,
    type TranscriptStorage,
} from '../src/localTranscripts'

const REDACTED = '⟦REDACTED:person⟧'

/** IndexedDB's contract in memory: values are cloned in and out, so a fresh reader sees only what
 *  was written — which is what a reload sees — and nothing answers once it is closed. */
function memoryStorage() {
    const meta = new Map<string, TranscriptMeta>()
    const data = new Map<string, StoredConversation>()
    const key = (user: string, conversationId: string) => JSON.stringify([user, conversationId])
    let closed = false
    const open = async () => {
        if (closed) throw new Error('closed')
    }
    const storage: TranscriptStorage = {
        async read(user, conversationId, now) {
            await open()
            const stored = data.get(key(user, conversationId))
            const row = meta.get(key(user, conversationId))
            if (row) meta.set(key(user, conversationId), { ...row, usedAt: now })
            return stored && structuredClone(stored)
        },
        async putTurn(user, conversationId, runId, turn, now) {
            await open()
            const turns = { ...data.get(key(user, conversationId))?.turns, [runId]: structuredClone(turn) }
            data.set(key(user, conversationId), { savedAt: now, turns })
            const bytes = Object.values(turns).reduce((sum, kept) => sum + kept.bytes, 0)
            const title = meta.get(key(user, conversationId))?.title
            meta.set(key(user, conversationId), { user, conversationId, savedAt: now, usedAt: now, bytes, ...(title === undefined ? {} : { title }) })
        },
        async putTitle(user, conversationId, title, now) {
            await open()
            const row = meta.get(key(user, conversationId))
            meta.set(key(user, conversationId), { user, conversationId, usedAt: now, bytes: 0, ...row, savedAt: now, title })
        },
        async list() {
            await open()
            return [...meta.values()].map((row) => ({ ...row }))
        },
        async remove(keys) {
            await open()
            for (const [user, conversationId] of keys) {
                meta.delete(key(user, conversationId))
                data.delete(key(user, conversationId))
            }
        },
        close() {
            closed = true
        },
    }
    const kept = () => [...meta.values()].map((row) => `${row.user}/${row.conversationId}`).sort()
    return { storage, kept, isClosed: () => closed }
}

function brokenStorage(): TranscriptStorage {
    const fail = () => Promise.reject(new DOMException('quota', 'QuotaExceededError'))
    return { read: fail, putTurn: fail, putTitle: fail, list: fail, remove: fail, close: () => {} }
}

function serverTurn(runId: string, text: string, user = 'question'): ReplayTurn {
    return {
        user: { message_id: `user-${runId}`, content: user },
        events: [
            { type: 'RUN_STARTED', threadId: 'thread', runId },
            { type: 'TEXT_MESSAGE_START', messageId: `reply-${runId}`, role: 'assistant' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: `reply-${runId}`, delta: text },
            { type: 'TEXT_MESSAGE_END', messageId: `reply-${runId}` },
            { type: 'RUN_FINISHED', threadId: 'thread', runId },
        ],
    }
}

function liveEntries(runId: string, text: string, user = 'question'): LogEntry[] {
    const [, ...events] = replayEntries([serverTurn(runId, text, user)])
    return [{ type: 'USER_MESSAGE', id: `local-${runId}`, content: user }, ...events]
}

function replayOf(turns: ReplayTurn[]): ConversationReplay {
    return { entries: replayEntries(turns), turns, feedback: new Map(), owned: true, permission: 'write' }
}

function texts(entries: readonly LogEntry[]): string[] {
    return entries.flatMap((entry) => {
        if (entry.type === 'TEXT_MESSAGE_CONTENT') return [entry.delta ?? '']
        if (entry.type === 'USER_MESSAGE') return [`> ${entry.content}`]
        return []
    })
}

async function settled() {
    for (let i = 0; i < 10; i++) await Promise.resolve()
}

afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

describe('merging a replay with kept turns', () => {
    it('substitutes kept turns in place, takes the rest from the server, and keeps the server order', () => {
        const turns = [
            serverTurn('run-1', `Hello ${REDACTED}`, `ask about ${REDACTED}`),
            serverTurn('run-2', 'from another device'),
            serverTurn('run-3', `Bye ${REDACTED}`),
        ]
        const kept = new Map([
            ['run-1', liveEntries('run-1', 'Hello Alice', 'ask about Alice')],
            ['run-3', liveEntries('run-3', 'Bye Alice')],
            ['run-elsewhere', liveEntries('run-elsewhere', 'not on the server')],
        ])

        const merged = mergeReplay({ entries: [], turns }, kept)

        expect(texts(merged)).toEqual([
            '> ask about Alice', 'Hello Alice',
            '> question', 'from another device',
            '> question', 'Bye Alice',
        ])
        // The server's id for the user message, not the one minted locally.
        expect(merged[0]).toMatchObject({ type: 'USER_MESSAGE', id: 'user-run-1' })
    })

    it('returns the server entries untouched when nothing is kept', () => {
        const replay = replayOf([serverTurn('run-1', REDACTED)])
        expect(mergeReplay(replay, new Map())).toBe(replay.entries)
    })

    it('keeps no turn for a send the server refused before the run started', () => {
        const log: LogEntry[] = [
            { type: 'USER_MESSAGE', id: 'refused', content: 'hi' },
            { type: 'RUN_ERROR', message: 'busy', code: 'conversation_busy' },
        ]
        expect(liveTurn(log, 0)).toBeNull()
        expect(liveTurn(liveEntries('run-1', 'ok'), 0)?.runId).toBe('run-1')
    })
})

describe('kept transcripts', () => {
    it('survive a reload: a fresh instance over the same storage reads what the last one kept', async () => {
        const { storage } = memoryStorage()
        new LocalTranscripts(storage, 'alice').save('thread', 'run-1', liveEntries('run-1', 'Hello Alice'))
        await settled()

        const turns = await new LocalTranscripts(storage, 'alice').turns('thread')

        expect(texts(turns.get('run-1') ?? [])).toEqual(['> question', 'Hello Alice'])
    })

    it('drop uploaded bytes and keep the rest of the user message', async () => {
        const { storage } = memoryStorage()
        const [user, ...rest] = liveEntries('run-1', 'ok')
        const withFile: LogEntry = { ...user, type: 'USER_MESSAGE', id: 'u', content: 'see', attachments: [{ name: 'a.png', mimeType: 'image/png', kind: 'image', data: 'AAAA' }] }
        new LocalTranscripts(storage, 'alice').save('thread', 'run-1', [withFile, ...rest])
        await settled()

        const [head] = (await new LocalTranscripts(storage, 'alice').turns('thread')).get('run-1') ?? []
        expect(head).toMatchObject({ attachments: [{ name: 'a.png' }] })
        expect(head).not.toHaveProperty('attachments.0.data')
    })

    it('are read only by the user who kept them, and leave with the user', async () => {
        const { storage, kept } = memoryStorage()
        new LocalTranscripts(storage, 'alice').save('thread', 'run-1', liveEntries('run-1', 'Hello Alice'))
        await settled()

        expect((await new LocalTranscripts(storage, 'bob').turns('thread')).size).toBe(0)
        await LocalTranscripts.retainOnly(storage, 'alice')
        expect(kept()).toEqual(['alice/thread'])
        await LocalTranscripts.retainOnly(storage, 'bob')
        expect(kept()).toEqual([])
    })

    it('are all deleted on sign-out', async () => {
        const { storage, kept } = memoryStorage()
        new LocalTranscripts(storage, 'alice').save('a', 'run-1', liveEntries('run-1', 'x'))
        new LocalTranscripts(storage, 'bob').save('b', 'run-2', liveEntries('run-2', 'y'))
        await settled()

        await LocalTranscripts.retainOnly(storage, null)

        expect(kept()).toEqual([])
    })

    it('expire after the TTL and are evicted least recently used first past the caps', async () => {
        const { storage, kept } = memoryStorage()
        let now = 0
        const local = new LocalTranscripts(storage, 'alice', {}, () => now)
        for (const id of ['old', 'a', 'b', 'c']) {
            local.save(id, `run-${id}`, liveEntries(`run-${id}`, id))
            await settled()
            now += 1000
        }
        await local.turns('a')

        await LocalTranscripts.retainOnly(storage, 'alice', { ttlMs: 3500, maxConversations: 2 }, now + 500)

        // `old` is past the TTL; of the rest, `a` was opened last and `c` written last.
        expect(kept()).toEqual(['alice/a', 'alice/c'])
    })

    it('ignore an expired conversation that has not been pruned yet', async () => {
        const { storage } = memoryStorage()
        let now = 0
        new LocalTranscripts(storage, 'alice', {}, () => now).save('thread', 'run-1', liveEntries('run-1', 'x'))
        await settled()
        now = 10_000

        expect((await new LocalTranscripts(storage, 'alice', { ttlMs: 5000 }, () => now).turns('thread')).size).toBe(0)
    })

    it('are evicted to fit the size cap', async () => {
        const { storage, kept } = memoryStorage()
        let now = 0
        const local = new LocalTranscripts(storage, 'alice', {}, () => now)
        local.save('small', 'run-1', liveEntries('run-1', 'x'))
        await settled()
        now = 1
        local.save('large', 'run-2', liveEntries('run-2', 'x'.repeat(5000)))
        await settled()

        await LocalTranscripts.retainOnly(storage, 'alice', { maxBytes: 5000 }, now)

        expect(kept()).toEqual(['alice/small'])
    })

    it('are forgotten with the conversation', async () => {
        const { storage, kept } = memoryStorage()
        const local = new LocalTranscripts(storage, 'alice')
        local.save('thread', 'run-1', liveEntries('run-1', 'x'))
        await settled()

        local.forget('thread')
        await settled()

        expect(kept()).toEqual([])
        expect((await local.turns('thread')).size).toBe(0)
    })

    it('keep nothing more of a forgotten conversation — a run it stopped closes after the forget', async () => {
        const { storage, kept } = memoryStorage()
        const local = new LocalTranscripts(storage, 'alice')
        local.forget('thread')
        local.save('thread', 'run-1', liveEntries('run-1', 'x'))
        local.save('other', 'run-2', liveEntries('run-2', 'y'))
        await settled()

        expect(kept()).toEqual(['alice/other'])
        expect((await local.turns('thread')).size).toBe(0)
    })

    it('read as nothing kept when storage fails, and never reject', async () => {
        const unhandled = vi.fn()
        process.on('unhandledRejection', unhandled)
        try {
            const local = new LocalTranscripts(brokenStorage(), 'alice')
            local.save('thread', 'run-1', liveEntries('run-1', 'x'))
            local.forget('other')
            await LocalTranscripts.retainOnly(brokenStorage(), 'alice')
            await settled()
            expect((await local.turns('thread')).size).toBe(0)
            await new Promise((resolve) => setTimeout(resolve, 0))
            expect(unhandled).not.toHaveBeenCalled()
        } finally {
            process.off('unhandledRejection', unhandled)
        }
    })

    it('give up on a read that does not answer in time', async () => {
        vi.useFakeTimers()
        const { storage } = memoryStorage()
        storage.read = () => new Promise(() => {})
        const read = new LocalTranscripts(storage, 'alice', { readTimeoutMs: 50 }).turns('thread')
        await vi.advanceTimersByTimeAsync(50)
        expect((await read).size).toBe(0)
    })
})

/** An `/agui` stub answering every run with one complete turn, echoing the run id the client minted. */
function answerRuns(reply: string) {
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
        const { threadId, runId } = JSON.parse(String(init!.body)) as { threadId: string; runId: string }
        const events = [
            { type: 'RUN_STARTED', threadId, runId },
            { type: 'TEXT_MESSAGE_START', messageId: `reply-${runId}`, role: 'assistant' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: `reply-${runId}`, delta: reply },
            { type: 'TEXT_MESSAGE_END', messageId: `reply-${runId}` },
            { type: 'RUN_FINISHED', threadId, runId },
        ]
        const body = events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('')
        return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } })
    }))
}

/** An `/agui` stub whose runs start, say `partial`, and stay open until the returned `finish`. */
function holdRuns() {
    const open: Array<() => void> = []
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
        const { threadId, runId } = JSON.parse(String(init!.body)) as { threadId: string; runId: string }
        const body = new ReadableStream<Uint8Array>({
            start(controller) {
                const encoder = new TextEncoder()
                const push = (event: unknown) => controller.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`))
                push({ type: 'RUN_STARTED', threadId, runId })
                push({ type: 'TEXT_MESSAGE_START', messageId: `reply-${runId}`, role: 'assistant' })
                push({ type: 'TEXT_MESSAGE_CONTENT', messageId: `reply-${runId}`, delta: 'partial' })
                open.push(() => {
                    push({ type: 'TEXT_MESSAGE_END', messageId: `reply-${runId}` })
                    push({ type: 'RUN_FINISHED', threadId, runId })
                    controller.close()
                })
            },
        })
        return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } })
    }))
    return () => open.splice(0).forEach((finish) => finish())
}

/** What the server saves of a log: the same turns, every reply redacted. */
function redactedReplay(log: readonly LogEntry[]): ConversationReplay {
    const turns: ReplayTurn[] = []
    for (const entry of log) {
        if (entry.type === 'USER_MESSAGE') {
            turns.push({ user: { message_id: entry.id, content: entry.content }, events: [] })
        } else if (entry.type === 'TEXT_MESSAGE_CONTENT') {
            turns.at(-1)!.events!.push({ ...entry, delta: REDACTED })
        } else if (entry.type !== 'CONFIRMATION_RESPONSE' && entry.type !== 'RUN_CANCELLED') {
            turns.at(-1)!.events!.push(entry)
        }
    }
    return replayOf(turns)
}

function shownText(controller: ConversationController): string[] {
    return controller.getState().store.getState().conversation.items
        .filter((item): item is TextItem => item.kind === 'text')
        .map((item) => item.text)
}

describe('the controller with local transcripts', () => {
    const controllers: ConversationController[] = []
    afterEach(() => controllers.splice(0).forEach((controller) => controller.dispose()))

    function setup(storage: TranscriptStorage | undefined, saved: { replay: ConversationReplay | null }) {
        return setupWith(storage, saved).controller
    }

    function setupWith(storage: TranscriptStorage | undefined, saved: { replay: ConversationReplay | null }) {
        const history = {
            load: vi.fn<HistoryClient['load']>().mockImplementation(async () => saved.replay!),
            resolveShareLink: vi.fn<HistoryClient['resolveShareLink']>(),
        }
        const controller = new ConversationController({ url: '/agui', history, shareAuth: 'expire', plugins: [], transcripts: storage })
        controllers.push(controller)
        return { controller, history }
    }

    /** A conversation `alice` streamed on this browser, saved redacted; its id. */
    async function keptByAlice(storage: TranscriptStorage, saved: { replay: ConversationReplay | null }) {
        const writer = setup(storage, saved)
        writer.setTranscriptUser('alice')
        return streamTurn(writer, saved)
    }

    async function streamTurn(controller: ConversationController, saved: { replay: ConversationReplay | null }) {
        const store = controller.getState().store
        store.sendMessage('Who is it?')
        await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
        saved.replay = redactedReplay(store.getState().log)
        await settled()
        return store.getState().conversation.threadId!
    }

    it('reopens this browser\'s turn unredacted, before and after a reload', async () => {
        answerRuns('It is Alice')
        const { storage } = memoryStorage()
        const saved = { replay: null as ConversationReplay | null }
        const controller = setup(storage, saved)
        controller.setTranscriptUser('alice')
        const id = await streamTurn(controller, saved)

        controller.newConversation()
        await controller.open(id)
        expect(shownText(controller)).toEqual(['It is Alice'])

        const reloaded = setup(storage, saved)
        reloaded.setTranscriptUser('alice')
        await reloaded.open(id)
        expect(shownText(reloaded)).toEqual(['It is Alice'])
    })

    it('shows the saved record to another user and deletes the previous user\'s copy', async () => {
        answerRuns('It is Alice')
        const { storage, kept } = memoryStorage()
        const saved = { replay: null as ConversationReplay | null }
        const controller = setup(storage, saved)
        controller.setTranscriptUser('alice')
        const id = await streamTurn(controller, saved)
        expect(kept()).toEqual([`alice/${id}`])

        controller.resetSession()
        controller.setTranscriptUser('bob')
        await settled()
        await controller.open(id)

        expect(shownText(controller)).toEqual([REDACTED])
        expect(kept()).toEqual([])
    })

    it('keeps nothing without storage — the default', async () => {
        answerRuns('It is Alice')
        const saved = { replay: null as ConversationReplay | null }
        const controller = setup(undefined, saved)
        controller.setTranscriptUser('alice')
        const id = await streamTurn(controller, saved)

        controller.newConversation()
        await controller.open(id)

        expect(shownText(controller)).toEqual([REDACTED])
    })

    it('keeps nothing until the gate names a user', async () => {
        answerRuns('It is Alice')
        const { storage, kept } = memoryStorage()
        const saved = { replay: null as ConversationReplay | null }
        const controller = setup(storage, saved)
        await streamTurn(controller, saved)
        expect(kept()).toEqual([])
    })

    it('falls back to the server replay when storage fails', async () => {
        answerRuns('It is Alice')
        const saved = { replay: null as ConversationReplay | null }
        const controller = setup(brokenStorage(), saved)
        controller.setTranscriptUser('alice')
        const id = await streamTurn(controller, saved)
        // The write failed; once it has settled nothing is held for this conversation.
        await new Promise((resolve) => setTimeout(resolve, 0))

        controller.newConversation()
        expect(await controller.open(id)).toBe(true)
        expect(shownText(controller)).toEqual([REDACTED])
    })

    it('folds the kept copy into a conversation opened before the user was named', async () => {
        answerRuns('It is Alice')
        const { storage } = memoryStorage()
        const saved = { replay: null as ConversationReplay | null }
        const id = await keptByAlice(storage, saved)

        const controller = setup(storage, saved)
        await controller.open(id)
        expect(shownText(controller)).toEqual([REDACTED])
        controller.setTranscriptUser('alice')

        await vi.waitFor(() => expect(shownText(controller)).toEqual(['It is Alice']))
    })

    it('reads the kept copy for a user named while the conversation was loading', async () => {
        answerRuns('It is Alice')
        const { storage } = memoryStorage()
        const saved = { replay: null as ConversationReplay | null }
        const id = await keptByAlice(storage, saved)

        const controller = setup(storage, saved)
        const opening = controller.open(id)
        controller.setTranscriptUser('alice')

        expect(await opening).toBe(true)
        expect(shownText(controller)).toEqual(['It is Alice'])
    })

    it('does not fold a conversation again when the user is named mid-run', async () => {
        answerRuns('It is Alice')
        const { storage } = memoryStorage()
        const saved = { replay: null as ConversationReplay | null }
        const id = await keptByAlice(storage, saved)
        const finish = holdRuns()

        const { controller, history } = setupWith(storage, saved)
        await controller.open(id)
        const store = controller.getState().store
        store.sendMessage('And now?')
        await vi.waitFor(() => expect(shownText(controller)).toEqual([REDACTED, 'partial']))
        controller.setTranscriptUser('alice')
        await settled()

        expect(history.load).toHaveBeenCalledTimes(1)
        expect(controller.getState().store).toBe(store)
        expect(shownText(controller)).toEqual([REDACTED, 'partial'])
        finish()
    })

    it('keeps no copy of a conversation deleted while it was answering', async () => {
        const finish = holdRuns()
        const { storage, kept } = memoryStorage()
        const saved = { replay: null as ConversationReplay | null }
        const controller = setup(storage, saved)
        controller.setTranscriptUser('alice')
        const store = controller.getState().store
        store.sendMessage('Who is it?')
        await vi.waitFor(() => expect(store.getState().conversation.threadId).not.toBeNull())
        const id = store.getState().conversation.threadId!

        // What the widget does on delete: forget, leave the conversation, forget again.
        controller.forgetTranscript(id)
        controller.newConversation()
        controller.forgetTranscript(id)
        finish()
        await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
        await settled()

        expect(kept()).toEqual([])
    })

    it('closes its storage when disposed', async () => {
        const { storage, isClosed } = memoryStorage()
        const controller = setup(storage, { replay: null })
        controller.setTranscriptUser('alice')

        controller.dispose()

        expect(isClosed()).toBe(true)
    })
})

const REDACTED_TITLE = 'Note on [client data] Contract'

/**
 * A server for the conversation list: `/agui` answers each run with one turn whose title event
 * says the next of `titles`, and saves that title redacted; `/api/conversations` lists every
 * conversation run so far under its saved title, and a rename saves the new name redacted too.
 */
function titleServer(titles: string[]) {
    const saved = new Map<string, string>()
    const redact = (title: string) => title.replace(/Roche/g, '[client data]')
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = input.toString()
        if (url.endsWith('/agui')) {
            const { threadId, runId, messages } = JSON.parse(String(init!.body)) as {
                threadId: string
                runId: string
                messages: { content: string }[]
            }
            const title = titles.shift()
            // The server titles a conversation once: from the agent's summary, else its first message.
            if (!saved.has(threadId)) saved.set(threadId, redact(title ?? messages.at(-1)!.content.slice(0, 80)))
            const events = [
                { type: 'RUN_STARTED', threadId, runId },
                { type: 'TEXT_MESSAGE_START', messageId: `reply-${runId}`, role: 'assistant' },
                { type: 'TEXT_MESSAGE_CONTENT', messageId: `reply-${runId}`, delta: 'ok' },
                { type: 'TEXT_MESSAGE_END', messageId: `reply-${runId}` },
                ...(title === undefined ? [] : [{ type: 'CUSTOM', name: 'ragbits.conversation_summary', value: { summary: title } }]),
                { type: 'RUN_FINISHED', threadId, runId },
            ]
            const body = events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('')
            return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } })
        }
        if (init?.method === 'PATCH') {
            const { conversation_id: id, title } = JSON.parse(String(init.body)) as { conversation_id: string; title: string }
            saved.set(id, redact(title))
            return Response.json({ title: redact(title) })
        }
        return Response.json({
            conversations: [...saved].map(([id, title]) => ({ conversation_id: id, title })),
        })
    }))
    return saved
}

describe('kept titles', () => {
    const controllers: ConversationController[] = []
    afterEach(() => controllers.splice(0).forEach((controller) => controller.dispose()))

    /** A widget's controller and the history client it hands the sidebar, as the hook wires them. */
    function widget(storage: TranscriptStorage | undefined, user: string | null = 'alice') {
        const client: HistoryClient = storage
            ? new KeptTitlesHistoryClient({ baseUrl: '' }, (): ConversationController => controller)
            : new HistoryClient({ baseUrl: '' })
        const controller: ConversationController = new ConversationController({
            url: '/agui', history: client, shareAuth: 'expire', plugins: [], transcripts: storage,
        })
        controllers.push(controller)
        if (user !== null) controller.setTranscriptUser(user)
        return { controller, client }
    }

    async function run(controller: ConversationController, text = 'Draft a note') {
        const store = controller.getState().store
        store.sendMessage(text)
        await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))
        return store.getState().conversation.threadId!
    }

    async function listed(client: HistoryClient) {
        return Object.fromEntries((await client.list()).map((row) => [row.conversationId, row.title]))
    }

    it('show the title this browser saw stream in, here and after a reload', async () => {
        titleServer(['Note on Roche Contract'])
        const { storage } = memoryStorage()
        const { controller, client } = widget(storage)
        const id = await run(controller)
        expect(await listed(client)).toEqual({ [id]: 'Note on Roche Contract' })

        await settled()
        expect(await listed(widget(storage).client)).toEqual({ [id]: 'Note on Roche Contract' })
    })

    it('are listed right after the run, before IndexedDB has them', async () => {
        titleServer(['Note on Roche Contract'])
        const { storage } = memoryStorage()
        storage.putTitle = () => new Promise(() => {})
        const { controller, client } = widget(storage)
        const id = await run(controller)

        expect(await listed(client)).toEqual({ [id]: 'Note on Roche Contract' })
    })

    it('keep the first run\'s title: a later run\'s summary does not replace it', async () => {
        titleServer(['Note on Roche Contract', 'Roche Contract Renewal'])
        const { storage } = memoryStorage()
        const { controller, client } = widget(storage)
        const id = await run(controller)
        await settled()
        await run(controller, 'And the renewal?')

        expect(await listed(client)).toEqual({ [id]: 'Note on Roche Contract' })
    })

    it('show the first message, unredacted, for an agent that streams no title', async () => {
        const saved = titleServer([])
        const { storage } = memoryStorage()
        const { controller, client } = widget(storage)
        const id = await run(controller, 'Draft a note about Roche')
        await settled()

        expect(saved.get(id)).toBe('Draft a note about [client data]')
        expect(await listed(client)).toEqual({ [id]: 'Draft a note about Roche' })
        expect(await listed(widget(storage).client)).toEqual({ [id]: 'Draft a note about Roche' })
    })

    it('retitle the rows of a server-contributed section too', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
            conversations: [{ conversation_id: 'a', title: 'Server A' }],
            sections: [{ id: 's', title: 'S', conversations: [{ conversation_id: 'b', title: 'Server B' }] }],
        }), { status: 200 })))
        const source = { keptTitles: async () => new Map([['b', 'Kept B']]), keepTitle: () => true }
        const client = new KeptTitlesHistoryClient({ baseUrl: '' }, () => source)

        const listing = await client.listWithSections()

        expect(listing.conversations.map((row) => row.title)).toEqual(['Server A'])
        expect(listing.sections[0].conversations.map((row) => row.title)).toEqual(['Kept B'])
    })

    it('keep a rename trimmed, as the server keeps it', async () => {
        titleServer(['Note on Roche Contract'])
        const { storage } = memoryStorage()
        const { controller, client } = widget(storage)
        const id = await run(controller)

        expect(await client.rename(id, '  Roche renewal  ')).toEqual({ title: 'Roche renewal' })
        expect(await listed(client)).toEqual({ [id]: 'Roche renewal' })
    })

    it('are kept apart from turns: a title survives the turn it came with being kept, in either order', async () => {
        const { storage } = memoryStorage()
        const local = new LocalTranscripts(storage, 'alice')
        local.saveTitle('a', 'Roche first')
        local.save('a', 'run-1', liveEntries('run-1', 'x'))
        local.save('b', 'run-2', liveEntries('run-2', 'y'))
        await settled()
        local.saveTitle('b', 'Roche second')
        await settled()

        const fresh = new LocalTranscripts(storage, 'alice')
        expect(Object.fromEntries(await fresh.titles())).toEqual({ a: 'Roche first', b: 'Roche second' })
        expect((await fresh.turns('a')).size).toBe(1)
    })

    it('do not take the server\'s stored title from a replayed conversation', async () => {
        const { storage } = memoryStorage()
        const turn = serverTurn('run-1', 'ok')
        turn.events!.splice(-1, 0, { type: 'CUSTOM', name: 'ragbits.conversation_summary', value: { summary: REDACTED_TITLE } })
        const history = {
            load: vi.fn<HistoryClient['load']>().mockResolvedValue(replayOf([turn])),
            resolveShareLink: vi.fn<HistoryClient['resolveShareLink']>(),
        }
        const controller = new ConversationController({ url: '/agui', history, shareAuth: 'expire', plugins: [], transcripts: storage })
        controllers.push(controller)
        controller.setTranscriptUser('alice')
        await controller.open('thread')
        expect(controller.getState().store.getState().conversation.title).toBe(REDACTED_TITLE)
        await settled()

        expect((await controller.keptTitles()).size).toBe(0)
    })

    it('keep the name the writer typed in a rename here', async () => {
        const saved = titleServer(['Note on Roche Contract'])
        const { storage } = memoryStorage()
        const { controller, client } = widget(storage)
        const id = await run(controller)

        expect(await client.rename(id, 'Roche pricing')).toEqual({ title: 'Roche pricing' })
        expect(saved.get(id)).toBe('[client data] pricing')
        await settled()
        expect(await listed(widget(storage).client)).toEqual({ [id]: 'Roche pricing' })
    })

    it('are forgotten with the conversation', async () => {
        const saved = titleServer(['Note on Roche Contract'])
        const { storage, kept } = memoryStorage()
        const { controller, client } = widget(storage)
        const id = await run(controller)

        controller.forgetTranscript(id)
        await settled()

        expect(kept()).toEqual([])
        expect(await listed(client)).toEqual({ [id]: saved.get(id) })
    })

    it('are not shown to another user', async () => {
        titleServer(['Note on Roche Contract'])
        const { storage } = memoryStorage()
        const id = await run(widget(storage).controller)
        await settled()

        expect(await listed(widget(storage, 'bob').client)).toEqual({ [id]: 'Note on [client data] Contract' })
    })

    it('leave the server\'s title where this browser kept none', async () => {
        titleServer(['Note on Roche Contract'])
        const { storage } = memoryStorage()
        const id = await run(widget(storage, null).controller)

        const { client } = widget(storage)
        expect(await listed(client)).toEqual({ [id]: 'Note on [client data] Contract' })
        expect(await client.rename(id, 'Roche pricing')).toEqual({ title: 'Roche pricing' })
        expect(await listed(widget(storage, null).client)).toEqual({ [id]: '[client data] pricing' })
    })

    it('fall back to the server\'s titles when storage fails', async () => {
        titleServer(['Note on Roche Contract'])
        const { controller, client } = widget(brokenStorage())
        const id = await run(controller)
        await new Promise((resolve) => setTimeout(resolve, 0))

        expect(await listed(client)).toEqual({ [id]: 'Note on [client data] Contract' })
    })

    it('give up on a read that does not answer in time', async () => {
        vi.useFakeTimers()
        const { storage } = memoryStorage()
        storage.list = () => new Promise(() => {})
        const titles = new LocalTranscripts(storage, 'alice', { readTimeoutMs: 50 }).titles()
        await vi.advanceTimersByTimeAsync(50)
        expect((await titles).size).toBe(0)
    })

    it('change nothing with local transcripts off — the default', async () => {
        titleServer(['Note on Roche Contract'])
        const { controller, client } = widget(undefined)
        const id = await run(controller)

        expect(await listed(client)).toEqual({ [id]: 'Note on [client data] Contract' })
        expect(controller.keepTitle(id, 'Roche pricing')).toBe(false)
        expect(await client.rename(id, 'Roche pricing')).toEqual({ title: '[client data] pricing' })
    })
})

describe('kept transcripts in IndexedDB', () => {
    it('use one database for a same-origin server on every route of the page', () => {
        const start = window.location.pathname
        try {
            window.history.pushState(null, '', '/')
            const fromRoot = transcriptsDbName('')
            window.history.pushState(null, '', '/conversation/c1')
            expect(transcriptsDbName('')).toBe(fromRoot)
            expect(transcriptsDbName('/')).toBe(fromRoot)
            expect(transcriptsDbName('/api')).not.toBe(fromRoot)
        } finally {
            window.history.pushState(null, '', start)
        }
    })

    const SERVER = 'https://chat.example/api'

    function turn(text: string): StoredTurn {
        const entries = liveEntries('run-1', text)
        return { entries, bytes: JSON.stringify(entries).length }
    }

    it('survive a reload: a fresh connection reads what the last one wrote', async () => {
        const factory = new IDBFactory()
        const writer = indexedDbTranscripts(SERVER, factory)!
        await writer.putTurn('alice', 'thread', 'run-1', turn('Hello Alice'), 1)
        writer.close()

        const stored = await indexedDbTranscripts(SERVER, factory)!.read('alice', 'thread', 2)

        expect(stored?.savedAt).toBe(1)
        expect(texts(stored?.turns['run-1']?.entries ?? [])).toEqual(['> question', 'Hello Alice'])
        expect(await indexedDbTranscripts(SERVER, factory)!.read('bob', 'thread', 2)).toBeUndefined()
    })

    it('mark a conversation used when it is read', async () => {
        const storage = indexedDbTranscripts(SERVER, new IDBFactory())!
        await storage.putTurn('alice', 'thread', 'run-1', turn('x'), 1)

        await storage.read('alice', 'thread', 5)

        await vi.waitFor(async () => expect((await storage.list())[0]).toMatchObject({ savedAt: 1, usedAt: 5 }))
    })

    it('keep a title beside the turns, whichever is written first', async () => {
        const storage = indexedDbTranscripts(SERVER, new IDBFactory())!
        await storage.putTitle('alice', 'a', 'Roche', 1)
        await storage.putTurn('alice', 'a', 'run-1', turn('x'), 2)
        await storage.putTurn('alice', 'b', 'run-1', turn('y'), 1)
        await storage.putTitle('alice', 'b', 'Roche too', 3)

        const metas = Object.fromEntries((await storage.list()).map((meta) => [meta.conversationId, meta]))
        expect(metas.a).toMatchObject({ title: 'Roche', savedAt: 2 })
        expect(metas.b).toMatchObject({ title: 'Roche too', savedAt: 3, bytes: turn('y').bytes })
        expect(await storage.read('alice', 'a', 4)).toBeDefined()
    })

    it('remove exactly the conversations named', async () => {
        const storage = indexedDbTranscripts(SERVER, new IDBFactory())!
        await storage.putTurn('alice', 'a', 'run-1', turn('x'), 1)
        await storage.putTurn('alice', 'b', 'run-1', turn('y'), 1)

        await storage.remove([['alice', 'a']])

        expect((await storage.list()).map((meta) => meta.conversationId)).toEqual(['b'])
        expect(await storage.read('alice', 'a', 2)).toBeUndefined()
    })

    it('keep only the current user\'s conversations', async () => {
        const storage = indexedDbTranscripts(SERVER, new IDBFactory())!
        await storage.putTurn('alice', 'a', 'run-1', turn('x'), 1)
        await storage.putTurn('bob', 'b', 'run-1', turn('y'), 1)

        await LocalTranscripts.retainOnly(storage, 'bob', {}, 2)

        expect((await storage.list()).map((meta) => `${meta.user}/${meta.conversationId}`)).toEqual(['bob/b'])
    })

    it('refuse every call once closed, without reopening', async () => {
        const factory = new IDBFactory()
        const open = vi.spyOn(factory, 'open')
        const storage = indexedDbTranscripts(SERVER, factory)!
        await storage.putTurn('alice', 'thread', 'run-1', turn('x'), 1)

        storage.close()

        await expect(storage.read('alice', 'thread', 2)).rejects.toThrow()
        await expect(storage.list()).rejects.toThrow()
        const unused = indexedDbTranscripts(SERVER, factory)!
        unused.close()
        await expect(unused.list()).rejects.toThrow()
        expect(open).toHaveBeenCalledTimes(1)
    })

    it('are kept apart per server, and pruning one server leaves the other\'s users', async () => {
        const factory = new IDBFactory()
        const one = indexedDbTranscripts('https://one.example/api/', factory)!
        const two = indexedDbTranscripts('https://two.example/api', factory)!
        await one.putTurn('alice', 'thread', 'run-1', turn('from one'), 1)
        await two.putTurn('bob', 'thread', 'run-1', turn('from two'), 1)

        await LocalTranscripts.retainOnly(one, 'alice', {}, 2)

        expect(await one.read('bob', 'thread', 2)).toBeUndefined()
        expect((await two.list()).map((meta) => meta.user)).toEqual(['bob'])
        const sameServer = indexedDbTranscripts('https://one.example/api', factory)!
        expect(await sameServer.read('alice', 'thread', 2)).toBeDefined()
    })
})
