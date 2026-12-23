/**
 * The widget's toast as a plugin reaches it: through the package entry, so an extension's UI can
 * say what an action did in one self-dismissing line.
 */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ToastProvider, useToast } from '../src'

afterEach(cleanup)
beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }))
afterEach(() => vi.useRealTimers())

function Notifier() {
    const { notify } = useToast()
    return (
        <button type="button" onClick={() => notify('Pull request #41 opened.')}>
            Submit
        </button>
    )
}

describe('useToast from the package entry', () => {
    it('shows the notice in a status line and lets it go after a while', () => {
        render(
            <ToastProvider>
                <Notifier />
            </ToastProvider>
        )
        fireEvent.click(screen.getByRole('button', { name: 'Submit' }))
        expect(screen.getByRole('status')).toHaveTextContent('Pull request #41 opened.')
        act(() => {
            vi.advanceTimersByTime(5000)
        })
        expect(screen.queryByRole('status')).toBeNull()
    })

    it('does nothing outside a widget, so a component renders alone', () => {
        render(<Notifier />)
        fireEvent.click(screen.getByRole('button', { name: 'Submit' }))
        expect(screen.queryByRole('status')).toBeNull()
    })
})
