/**
 * Telling the writer when a turn was refused or dropped (#240).
 *
 * Two server outcomes leave a message on screen looking sent while nothing was stored:
 * `conversation_busy` (the turn never started) and `turn_not_saved` (it ran, then the persist was
 * dropped because the conversation was erased or the write grant revoked mid-run). The fold has to
 * make both legible to the notice, and the refused one has to hand the writer their text back.
 */
import { describe, expect, it } from 'vitest'
import { ChatStore } from '../src/store'
import { foldLog } from '../src/reducer'
import type { LogEntry } from '../src/reducer'

function newStore(): ChatStore {
    return new ChatStore({ url: 'http://unused.invalid/agui' })
}

/** The wire frames of one complete, successful turn, as an adapter emits them. */
const COMPLETED_TURN: LogEntry[] = [
    { type: 'RUN_STARTED', threadId: 'c1', runId: 'run-1' },
    { type: 'TEXT_MESSAGE_START', messageId: 'm1' },
    { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'a reply nobody will keep' },
    { type: 'TEXT_MESSAGE_END', messageId: 'm1' },
    { type: 'RUN_FINISHED', threadId: 'c1', runId: 'run-1' },
]

describe('the fold makes a refused or dropped turn legible to the notice', () => {
    it('carries the error code, not just its message', () => {
        const conv = foldLog([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])
        // Without this the notice cannot tell a refusal from a transport error at all: `error` holds
        // the wording, and the timeline block that used to carry the code is suppressed below.
        expect(conv.errorCode).toBe('conversation_busy')
    })

    it('clears the code when the next run starts', () => {
        const conv = foldLog([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
            { type: 'RUN_STARTED', threadId: 'c1', runId: 'run-2' },
        ])
        expect(conv.errorCode).toBeNull()
    })

    it('records a notice-owned error without a timeline block', () => {
        const conv = foldLog([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])
        // The notice is the single rendering — a red block and a banner saying different words
        // about one event is the duplication this change exists to remove.
        expect(conv.items.filter((item) => item.kind === 'error')).toHaveLength(0)
        expect(conv.status).toBe('error')
    })

    it('still shows a timeline block for every other error code', () => {
        const conv = foldLog([
            { type: 'RUN_ERROR', message: 'the model fell over', code: 'agent_error' },
        ])
        expect(conv.items.filter((item) => item.kind === 'error')).toHaveLength(1)
    })

    it('lets a completed run that failed to persist end in error', () => {
        // The novelty of this design: RUN_FINISHED means the reply completed, not that the turn
        // persisted, so a terminal error may follow it and supersedes the terminal status. If the
        // fold ever grows an "ignore events after the run finished" guard, this is what catches it.
        const finished = foldLog(COMPLETED_TURN)
        expect(finished.status).toBe('idle')

        const dropped = foldLog([
            ...COMPLETED_TURN,
            { type: 'RUN_ERROR', message: "this turn wasn't saved", code: 'turn_not_saved' },
        ])
        expect(dropped.status).toBe('error')
        expect(dropped.errorCode).toBe('turn_not_saved')
        expect(dropped.items.filter((item) => item.kind === 'error')).toHaveLength(0)
    })
})

describe('a refused turn hands the writer their message back', () => {
    it('retracts the sent message and returns it as a draft', () => {
        const store = newStore()
        store.sendMessage('hi')
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])

        const { conversation } = store.getState()
        expect(conversation.items.filter((item) => item.kind === 'user')).toHaveLength(0)
        expect(store.getState().refusedDraft).toEqual({ text: 'hi', taken: false })
    })

    it('returns the attachments with the retracted draft', () => {
        const store = newStore()
        const attachments = [
            { name: 'a.png', mimeType: 'image/png', kind: 'image' as const, data: 'AAAA' },
        ]
        store.sendMessage('look', attachments)
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])

        // Safe to hand back: `conversation_busy` is raised before the producer task exists, so the
        // attachments were never dehydrated to blobs — nothing server-side to orphan.
        expect(store.getState().refusedDraft?.attachments).toEqual(attachments)
    })

    it('leaves the sent message alone for any other error code', () => {
        const store = newStore()
        store.sendMessage('hi')
        store.append([{ type: 'RUN_ERROR', message: 'the model fell over', code: 'agent_error' }])

        const { conversation, refusedDraft } = store.getState()
        expect(conversation.items.filter((item) => item.kind === 'user')).toHaveLength(1)
        expect(refusedDraft).toBeNull()
    })

    it('does not retract on not_found, which would invite a doomed re-send', () => {
        const store = newStore()
        store.sendMessage('let me in')
        store.append([
            { type: 'RUN_ERROR', message: 'conversation not found', code: 'not_found' },
        ])

        // `not_found` also means nothing was stored, so retracting looks reasonable — but the
        // conversation is one this writer may not write to, and handing the text back invites a
        // re-send that fails identically. The exclusion is deliberate (ADR 0056) and would
        // otherwise be enforced by nothing: widening `isRefusal` breaks only this test.
        expect(store.getState().refusedDraft).toBeNull()
        expect(
            store.getState().conversation.items.filter((item) => item.kind === 'user')
        ).toHaveLength(1)
    })

    it("retracts only the writer's own message, never a foreign one", () => {
        const store = newStore()
        store.sendMessage('mine')
        // A shared conversation has more than one writer. Retracting by position would take
        // whatever happens to be last — and restore someone else's text into this composer.
        store.append([
            { type: 'USER_MESSAGE', id: 'foreign-1', content: 'theirs' },
        ])
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])

        const users = store
            .getState()
            .conversation.items.filter((item) => item.kind === 'user')
        expect(users).toHaveLength(1)
        expect(store.getState().refusedDraft?.text).toBe('mine')
    })

    it('retracts nothing when the message it sent is already gone', () => {
        const store = newStore()
        store.sendMessage('hi')
        store.loadLog([]) // e.g. the conversation was reloaded while the send was in flight
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])

        // Never assert a location for text that cannot be seen: with nothing to retract there is no
        // draft, and the notice must not claim the message is back in the composer.
        expect(store.getState().refusedDraft).toBeNull()
    })

    it('clears the returned draft on the next send', () => {
        const store = newStore()
        store.sendMessage('hi')
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])
        expect(store.getState().refusedDraft).not.toBeNull()

        // A refusal ends the run, and the transport's `onClose` returns the store to idle. Without
        // standing in for that here the next send hits the streaming guard and never happens — and
        // a draft must certainly survive a send that did not occur.
        store.stop()

        store.sendMessage('second go')
        expect(store.getState().refusedDraft).toBeNull()
    })

    it('retracts a refusal that arrives buffered through the stream', () => {
        const store = newStore()
        store.sendMessage('hi')
        // The real transport path: wire events are buffered and folded on a flush tick, which is a
        // different code path from the direct `append` the tests above use.
        store.ingest({
            type: 'RUN_ERROR',
            message: 'someone else is replying',
            code: 'conversation_busy',
        })
        store.flushBuffer()

        expect(store.getState().refusedDraft?.text).toBe('hi')
        expect(
            store.getState().conversation.items.filter((item) => item.kind === 'user')
        ).toHaveLength(0)
    })

    it('keeps the draft if the retraction is driven a second time', () => {
        const store = newStore()
        store.sendMessage('hi')
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])
        expect(store.getState().refusedDraft?.text).toBe('hi')

        // A second refusal frame for a turn already retracted must not walk back the draft it
        // correctly produced — the retraction is keyed on a pending id that is already spent.
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])

        expect(store.getState().refusedDraft?.text).toBe('hi')
    })

    it('still reports the error code after the retraction refolds the log', () => {
        const store = newStore()
        store.sendMessage('hi')
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])

        // The splice removes the user message and refolds from scratch; the RUN_ERROR stays, so the
        // code the notice branches on has to survive that second fold. Without this, step 6's hook
        // would read a null code and show the divergence banner instead.
        expect(store.getState().conversation.errorCode).toBe('conversation_busy')
    })

    it('survives a stale RUN_STARTED still sitting in the buffer', () => {
        const store = newStore()
        // `sendMessage` calls `append`, which drains the buffer before folding its own entries.
        // With the pending id assigned *before* that call, this buffered RUN_STARTED would be
        // folded on the way through and clear the id — and the refusal below would retract
        // nothing, losing the writer's message with no error anywhere. Assigning after `append`
        // is what makes this pass; it is the difference between safe-by-ordering and safe.
        store.ingest({ type: 'RUN_STARTED', threadId: 'c1', runId: 'run-0' })
        store.sendMessage('hi')
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])

        expect(store.getState().refusedDraft?.text).toBe('hi')
    })

    it('marks the draft taken once the composer has it', () => {
        const store = newStore()
        store.sendMessage('hi')
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])

        store.markRefusedDraftTaken()

        // `taken` is tracked at the source rather than inferred from `refusedDraft === null`,
        // because never-set is a reachable state (see the test above) and the two must not look alike.
        expect(store.getState().refusedDraft?.taken).toBe(true)
    })

    it('does not carry a held draft into a log loaded from the server', () => {
        // A draft belongs to the conversation it was refused in. `loadLog` is the replay path, so
        // the entries arriving are usually a *different* conversation — and the composer takes a
        // draft automatically when it is empty, which is what a freshly opened one is. Every open
        // builds a new store today, so nothing observes this; pinning it here is what keeps the
        // invariant from depending on a caller two files away.
        const store = newStore()
        store.sendMessage('meant for the other conversation')
        store.append([
            { type: 'RUN_ERROR', message: 'someone else is replying', code: 'conversation_busy' },
        ])
        expect(store.getState().refusedDraft?.text).toBe('meant for the other conversation')

        store.loadLog([
            { type: 'USER_MESSAGE', id: 'u-other', content: 'someone else entirely' },
        ])

        expect(store.getState().refusedDraft).toBeNull()
    })
})
