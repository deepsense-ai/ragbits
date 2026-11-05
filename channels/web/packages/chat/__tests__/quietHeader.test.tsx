/**
 * The header stays quiet (ADR 0230): the status speaks only when the person has something to do
 * or something went wrong, and the account row names who is signed in by their initials.
 */
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import type { ConversationStatus } from '@ragbits/agui'
import { Header } from '../src/components/Header'
import { AccountRow, initials } from '../src/components/AccountRow'

afterEach(cleanup)

const renderHeader = (status: ConversationStatus, streaming = false) =>
    render(<Header threadId="t1" status={status} streaming={streaming} />)

describe('the header status', () => {
    it.each([
        ['idle', false],
        ['running', false],
        ['running', true],
    ] as const)('says nothing while %s (streaming: %s)', (status, streaming) => {
        const { container } = renderHeader(status, streaming)
        expect(container.querySelector('.agui-status')).toBeNull()
    })

    it.each(['awaiting-confirmation', 'error'] as const)('speaks up when %s', (status) => {
        const { container } = renderHeader(status)
        expect(container.querySelector('.agui-status')).not.toBeNull()
    })
})

describe('the account row', () => {
    it.each([
        ['jan.kowalski@example.com', 'JK'],
        ['ada@example.com', 'AD'],
        ['mary-jane_watson@example.com', 'MJ'],
    ])('draws %s as %s', (username, expected) => {
        expect(initials(username)).toBe(expected)
    })

    it('renders nothing when it has nothing to offer', () => {
        const { container } = render(<AccountRow username={null} />)
        expect(container).toBeEmptyDOMElement()
    })

    it('names the signed-in person beside the session controls', () => {
        render(<AccountRow username="jan.kowalski@example.com" onSignOut={() => {}} />)
        expect(screen.getByLabelText(/signed in as jan.kowalski@example.com/i)).toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Sign out' })).toBeInTheDocument()
    })
})
