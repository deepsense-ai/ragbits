import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { foldLog } from '@ragbits/agui'
import type { MessageFeedback, TimelineItem } from '@ragbits/agui'
import { scenarioByKey } from '@ragbits/agui/fixtures'
import { ConversationView } from '@ragbits/agui-react'
import type { FeedbackApi } from '@ragbits/agui-react'

afterEach(cleanup)

/** A finished single-reply conversation — one rateable assistant message. */
function itemsOf(key = 'text') {
    const fixture = scenarioByKey(key)
    if (!fixture) throw new Error(`no scenario: ${key}`)
    return foldLog(fixture.log).items
}

function api(overrides: Partial<FeedbackApi> = {}): FeedbackApi {
    return {
        allowUp: true,
        allowDown: true,
        categories: ['incorrect', 'slow'],
        onRate: vi.fn(),
        ...overrides,
    }
}

describe('feedback affordance', () => {
    it('renders nothing at all when the host wires no feedback', () => {
        render(<ConversationView items={itemsOf()} />)
        expect(screen.queryByLabelText('Good response')).toBeNull()
        expect(screen.queryByLabelText('Bad response')).toBeNull()
    })

    it('rates a message by its AG-UI message id', () => {
        const feedback = api()
        render(<ConversationView items={itemsOf()} feedback={feedback} />)

        fireEvent.click(screen.getAllByLabelText('Good response')[0])
        expect(feedback.onRate).toHaveBeenCalledWith('msg-text', 'up')
    })

    it('lights the thumb the SERVER holds, not the one that was clicked', () => {
        const ratings = new Map<string, MessageFeedback>([
            ['msg-text', { rating: 'down', category: 'incorrect', comment: null }],
        ])
        render(
            <ConversationView
                items={itemsOf()}
                feedback={api()}
                ratings={ratings}
            />
        )
        expect(screen.getAllByLabelText('Bad response')[0]).toHaveAttribute(
            'aria-pressed',
            'true'
        )
        expect(screen.getAllByLabelText('Good response')[0]).toHaveAttribute(
            'aria-pressed',
            'false'
        )
    })

    it('takes the rating back when the lit thumb is pressed again', () => {
        const feedback = api()
        const ratings = new Map<string, MessageFeedback>([
            ['msg-text', { rating: 'up', category: null, comment: null }],
        ])
        render(
            <ConversationView
                items={itemsOf()}
                feedback={feedback}
                ratings={ratings}
            />
        )

        fireEvent.click(screen.getAllByLabelText('Good response')[0])
        expect(feedback.onRate).toHaveBeenCalledWith('msg-text', null)
    })

    it('saves the down-rating immediately, then offers the optional note', () => {
        const feedback = api()
        render(<ConversationView items={itemsOf()} feedback={feedback} />)

        fireEvent.click(screen.getAllByLabelText('Bad response')[0])
        // The signal is recorded on the click — not held hostage until the form is filled in.
        expect(feedback.onRate).toHaveBeenCalledWith('msg-text', 'down')

        fireEvent.click(screen.getByRole('button', { name: 'Incorrect' }))
        fireEvent.change(screen.getByPlaceholderText(/What went wrong/), {
            target: { value: '  it invented a city  ' },
        })
        fireEvent.click(screen.getByRole('button', { name: 'Send' }))

        expect(feedback.onRate).toHaveBeenLastCalledWith('msg-text', 'down', {
            category: 'incorrect',
            comment: 'it invented a city',
        })
    })

    it('keeps the rating when the note is skipped', () => {
        const feedback = api()
        render(<ConversationView items={itemsOf()} feedback={feedback} />)

        fireEvent.click(screen.getAllByLabelText('Bad response')[0])
        fireEvent.click(screen.getByRole('button', { name: 'Skip' }))

        expect(feedback.onRate).toHaveBeenCalledTimes(1) // the 'down' still stands
        expect(screen.queryByPlaceholderText(/What went wrong/)).toBeNull()
    })

    it('disables the thumbs while a write is in flight, so a double-click cannot race', () => {
        render(
            <ConversationView
                items={itemsOf()}
                feedback={api()}
                pendingRatings={new Set(['msg-text'])}
            />
        )
        expect(screen.getAllByLabelText('Good response')[0]).toBeDisabled()
        expect(screen.getAllByLabelText('Bad response')[0]).toBeDisabled()
    })

    it('disables the note Send button while a write is in flight', () => {
        // The thumbs were guarded but Send was not, so the note could be submitted while the bare
        // rating was still in flight — two writes racing over the same row.
        const feedback = api()
        const { rerender } = render(
            <ConversationView items={itemsOf()} feedback={feedback} />
        )
        fireEvent.click(screen.getAllByLabelText('Bad response')[0])

        rerender(
            <ConversationView
                items={itemsOf()}
                feedback={feedback}
                pendingRatings={new Set(['msg-text'])}
            />
        )
        expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled()
    })

    it('presses a thumb WITHOUT detail, so the server keeps any note already written', () => {
        // `onRate` must be called with no third argument. Passing `{category: null, comment: null}`
        // here would tell the server to wipe the note — which is exactly the bug this guards.
        const feedback = api()
        const ratings = new Map<string, MessageFeedback>([
            ['msg-text', { rating: 'down', category: 'incorrect', comment: 'note' }],
        ])
        render(
            <ConversationView
                items={itemsOf()}
                feedback={feedback}
                ratings={ratings}
            />
        )

        fireEvent.click(screen.getAllByLabelText('Good response')[0])
        expect(feedback.onRate).toHaveBeenCalledWith('msg-text', 'up')
        expect(feedback.onRate).toHaveBeenCalledTimes(1)
    })

    it('offers only the thumbs the server enabled', () => {
        render(
            <ConversationView
                items={itemsOf()}
                feedback={api({ allowUp: false })}
            />
        )
        expect(screen.queryByLabelText('Good response')).toBeNull()
        expect(screen.getAllByLabelText('Bad response')).toHaveLength(1)
    })

})

describe('the error row', () => {
    const errorItems: TimelineItem[] = [
        {
            kind: 'error',
            key: 'error:1',
            message: 'agent run failed: upstream timeout',
            code: 'agent_error',
        },
    ]

    it('has no thumbs and no inline report link — a crash is reported from the header', () => {
        render(<ConversationView items={errorItems} feedback={api()} />)
        expect(screen.queryByLabelText('Good response')).toBeNull()
        expect(screen.queryByLabelText('Bad response')).toBeNull()
        expect(screen.queryByRole('button', { name: /Report/ })).toBeNull()
    })
})
