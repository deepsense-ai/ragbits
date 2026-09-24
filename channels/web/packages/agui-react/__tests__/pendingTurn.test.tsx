/**
 * The waits either side of a reply have to be visible.
 *
 * Before this, the only sign a turn was in flight was the composer's send button turning into
 * a stop button. The timeline showed nothing at all between the user's message and the first
 * token — seconds of it on every turn, because time to first token is the model's, not ours —
 * and nothing distinguished the window after the reply completed while the server was still
 * committing the turn.
 */
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { foldLog } from '@ragbits/agui'
import { ConversationView } from '@ragbits/agui-react'

afterEach(cleanup)

const SENT = foldLog([{ type: 'USER_MESSAGE', id: 'u1', content: 'hello' }]).items

const REPLIED = foldLog([
    { type: 'USER_MESSAGE', id: 'u1', content: 'hello' },
    { type: 'RUN_STARTED', threadId: 'c1', runId: 'r1' },
    { type: 'TEXT_MESSAGE_START', messageId: 'm1' },
    { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'hi there' },
    { type: 'TEXT_MESSAGE_END', messageId: 'm1' },
]).items

describe('the pending indicator', () => {
    it('shows nothing when no turn is in flight', () => {
        render(<ConversationView items={REPLIED} phase="idle" />)
        expect(screen.queryByRole('status')).not.toBeInTheDocument()
    })

    it('shows nothing while the agent is producing output', () => {
        // The output is the feedback; a spinner next to streaming text is noise.
        render(<ConversationView items={REPLIED} phase="responding" />)
        expect(screen.queryByRole('status')).not.toBeInTheDocument()
    })

    it('announces the wait before the first token', () => {
        render(<ConversationView items={SENT} phase="waiting" />)
        const status = screen.getByRole('status')
        expect(status).toBeInTheDocument()
        expect(status).toHaveTextContent(/\S/)
    })

    it('announces the wait after the reply, while the turn is still being saved', () => {
        render(<ConversationView items={REPLIED} phase="finishing" />)
        expect(screen.getByRole('status')).toBeInTheDocument()
    })

    it('distinguishes the two waits, so neither reads as the other', () => {
        const { unmount } = render(<ConversationView items={SENT} phase="waiting" />)
        const waiting = screen.getByRole('status').textContent
        unmount()
        render(<ConversationView items={REPLIED} phase="finishing" />)
        expect(screen.getByRole('status').textContent).not.toBe(waiting)
    })

    it('puts the indicator last, after everything already in the timeline', () => {
        const { container } = render(
            <ConversationView items={REPLIED} phase="finishing" />
        )
        const rows = container.querySelectorAll('.agui-timeline > li')
        expect(rows[rows.length - 1]).toContainElement(screen.getByRole('status'))
    })

    it('defaults to showing nothing, so read-only renders are unchanged', () => {
        // Replay and fixture renders pass no phase at all.
        render(<ConversationView items={REPLIED} />)
        expect(screen.queryByRole('status')).not.toBeInTheDocument()
    })
})
