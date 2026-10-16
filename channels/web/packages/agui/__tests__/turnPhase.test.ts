/**
 * Where a turn in flight has got to, so the UI can say so.
 *
 * `connection` only distinguishes "a run is open" from "no run is open", which leaves the two
 * waits a user actually notices indistinguishable from streaming: the gap before the agent's
 * first output (seconds, dominated by the model's time to first token) and the gap after the
 * reply is complete while the server still commits the turn. `phase` names both.
 */
import { describe, expect, it } from 'vitest'
import { ChatStore } from '../src/store'
import type { LogEntry } from '../src/reducer'

function newStore(): ChatStore {
    return new ChatStore({ url: 'http://unused.invalid/agui' })
}

/** Fold entries in synchronously, the way the flush tick would. */
function feed(store: ChatStore, ...entries: LogEntry[]): void {
    store.append(entries)
}

describe('turn phase', () => {
    it('is idle before anything is sent', () => {
        expect(newStore().getState().phase).toBe('idle')
    })

    it('is waiting from the moment the message is sent, before the server answers', () => {
        const store = newStore()
        store.sendMessage('hi')
        // Not on RUN_STARTED: the indicator has to appear on the user's own action, or the
        // first ~100ms of every turn still looks like nothing happened.
        expect(store.getState().phase).toBe('waiting')
    })

    it('stays waiting once the run is accepted but nothing has been produced', () => {
        const store = newStore()
        store.sendMessage('hi')
        feed(store, { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' })
        expect(store.getState().phase).toBe('waiting')
    })

    it.each([
        ['text', { type: 'TEXT_MESSAGE_START', messageId: 'm1' }],
        ['a tool call', { type: 'TOOL_CALL_START', toolCallId: 't1', toolCallName: 'search' }],
        ['reasoning', { type: 'REASONING_START' }],
        ['thinking', { type: 'THINKING_START' }],
    ] as [string, LogEntry][])('switches to responding on the first %s', (_label, event) => {
        const store = newStore()
        store.sendMessage('hi')
        feed(store, { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' })
        feed(store, event)
        expect(store.getState().phase).toBe('responding')
    })

    it('switches to finishing when the reply completes but the stream is still open', () => {
        const store = newStore()
        store.sendMessage('hi')
        feed(
            store,
            { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' },
            { type: 'TEXT_MESSAGE_START', messageId: 'm1' },
            { type: 'TEXT_MESSAGE_END', messageId: 'm1' }
        )
        feed(store, { type: 'RUN_FINISHED', threadId: 'c1', runId: 'r1' })
        // The server holds the stream open past RUN_FINISHED to commit the turn and stream its
        // after-reply work. `finishing` is what lets the UI say that honestly instead of offering
        // a Stop button for a reply that already finished — and `replyFinished` lets it send again.
        expect(store.getState().phase).toBe('finishing')
        expect(store.getState().connection).toBe('streaming')
        expect(store.getState().replyFinished).toBe(true)
    })

    it('takes the last word in a batch that both produces and finishes', () => {
        const store = newStore()
        store.sendMessage('hi')
        feed(
            store,
            { type: 'TEXT_MESSAGE_START', messageId: 'm1' },
            { type: 'RUN_FINISHED', threadId: 'c1', runId: 'r1' }
        )
        expect(store.getState().phase).toBe('finishing')
    })

    it('treats a failed run as finishing, not as still responding', () => {
        const store = newStore()
        store.sendMessage('hi')
        feed(store, { type: 'RUN_ERROR', message: 'nope', code: 'conversation_busy' })
        expect(store.getState().phase).toBe('finishing')
    })

    it('stays waiting through the context readings sent before the model answers', () => {
        const store = newStore()
        store.sendMessage('hi')
        feed(store, { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' })
        feed(store, { type: 'CUSTOM', name: 'ragbits.context_usage', value: { used_tokens: 1, budget_tokens: 10 } })
        expect(store.getState().phase).toBe('waiting')
    })

    it('waits for the answer again once a compaction is done', () => {
        const store = newStore()
        store.sendMessage('hi')
        feed(store, { type: 'CUSTOM', name: 'ragbits.compaction', value: { phase: 'started', reason: 'auto' } })
        // The compaction's own status is on screen while it runs, so no pending row beside it.
        expect(store.getState().phase).toBe('responding')
        feed(store, { type: 'CUSTOM', name: 'ragbits.compaction', value: { phase: 'done', reason: 'auto' } })
        expect(store.getState().phase).toBe('waiting')
    })

    it('returns to idle when the run is stopped', () => {
        const store = newStore()
        store.sendMessage('hi')
        feed(store, { type: 'TEXT_MESSAGE_START', messageId: 'm1' })
        store.stop()
        expect(store.getState().phase).toBe('idle')
        expect(store.getState().connection).toBe('idle')
    })

    it('goes back to waiting when a confirmation resumes the run', () => {
        const store = newStore()
        store.sendMessage('hi')
        feed(store, { type: 'TEXT_MESSAGE_START', messageId: 'm1' })
        store.stop()
        store.respondToConfirmation('conf-1', true)
        expect(store.getState().phase).toBe('waiting')
    })
})
