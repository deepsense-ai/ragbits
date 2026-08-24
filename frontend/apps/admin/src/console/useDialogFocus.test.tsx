/**
 * The three obligations `aria-modal="true"` takes on. Each of these failing is a keyboard user
 * operating the page behind the backdrop, which is invisible in a screenshot and obvious with a Tab
 * key — so they are asserted here rather than left to review.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, describe, expect, it } from 'vitest'
import { useDialogFocus } from './useDialogFocus'

afterEach(cleanup)

/** A page with a trigger, a dialog holding two controls, and a control the dialog must exclude. */
function Page() {
    const [open, setOpen] = useState(false)
    const dialog = useDialogFocus(open)
    return (
        <div>
            <button onClick={() => setOpen(true)}>Open access</button>
            <button>Behind the backdrop</button>
            {open && (
                <section
                    role="dialog"
                    aria-modal="true"
                    tabIndex={-1}
                    ref={dialog as React.RefObject<HTMLElement>}
                    aria-label="User access"
                >
                    <button>First</button>
                    <button onClick={() => setOpen(false)}>Close</button>
                </section>
            )}
        </div>
    )
}

describe('useDialogFocus', () => {
    it('moves focus into the dialog when it opens', () => {
        render(<Page />)
        fireEvent.click(screen.getByRole('button', { name: 'Open access' }))

        // Not left on the trigger behind the backdrop, and not dropped to <body>.
        expect(document.activeElement).toBe(screen.getByRole('button', { name: 'First' }))
    })

    it('wraps Tab within the dialog instead of leaking to the page behind it', () => {
        render(<Page />)
        fireEvent.click(screen.getByRole('button', { name: 'Open access' }))
        const first = screen.getByRole('button', { name: 'First' })
        const close = screen.getByRole('button', { name: 'Close' })

        close.focus()
        fireEvent.keyDown(window, { key: 'Tab' })
        expect(document.activeElement).toBe(first)

        first.focus()
        fireEvent.keyDown(window, { key: 'Tab', shiftKey: true })
        expect(document.activeElement).toBe(close)
    })

    it('pulls focus back in if it escaped the dialog by another route', () => {
        render(<Page />)
        fireEvent.click(screen.getByRole('button', { name: 'Open access' }))

        screen.getByRole('button', { name: 'Behind the backdrop' }).focus()
        fireEvent.keyDown(window, { key: 'Tab' })

        expect(document.activeElement).toBe(screen.getByRole('button', { name: 'First' }))
    })

    it('returns focus to whatever opened it', () => {
        render(<Page />)
        const trigger = screen.getByRole('button', { name: 'Open access' })
        trigger.focus()
        fireEvent.click(trigger)
        fireEvent.click(screen.getByRole('button', { name: 'Close' }))

        // Dropping focus to <body> would restart the user's traversal from the top of the page.
        expect(document.activeElement).toBe(trigger)
    })
})
