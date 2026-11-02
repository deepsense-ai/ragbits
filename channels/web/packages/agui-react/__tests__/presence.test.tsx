/**
 * An overlay's exit: closed at once for everything but the paint, gone after `EXIT_MS`, and every
 * opening a fresh mount.
 */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { EXIT_MS, Presence, useLeaving } from '../src/components/Presence'

afterEach(() => {
    cleanup()
    vi.useRealTimers()
})

function Dialog({ label }: { label: string }) {
    const [typed, setTyped] = useState('')
    const leaving = useLeaving()
    return (
        <div role="dialog" aria-label={label} data-leaving={leaving || undefined}>
            <input aria-label="field" value={typed} onChange={(event) => setTyped(event.target.value)} />
        </div>
    )
}

function Owner() {
    const [target, setTarget] = useState<string | null>(null)
    return (
        <>
            <button type="button" onClick={() => setTarget(target ? null : 'Share')}>
                toggle
            </button>
            <Presence show={target !== null}>{target && <Dialog label={target} />}</Presence>
        </>
    )
}

describe('Presence', () => {
    it('keeps the last content inert and hidden for the exit, then unmounts it', () => {
        vi.useFakeTimers()
        const { container } = render(<Owner />)
        fireEvent.click(screen.getByText('toggle'))
        expect(screen.getByRole('dialog', { name: 'Share' })).toBeInTheDocument()

        fireEvent.click(screen.getByText('toggle'))
        expect(screen.queryByRole('dialog')).toBeNull()
        const leaving = container.querySelector('[data-agui-leaving]') as HTMLElement
        expect(leaving.inert).toBe(true)
        expect(leaving.querySelector('[data-leaving]')).toHaveAttribute('aria-label', 'Share')

        act(() => vi.advanceTimersByTime(EXIT_MS))
        expect(container.querySelector('.agui-presence')).toBeNull()
    })

    it('reopening during the exit starts a fresh mount', () => {
        vi.useFakeTimers()
        render(<Owner />)
        fireEvent.click(screen.getByText('toggle'))
        fireEvent.change(screen.getByLabelText('field'), { target: { value: 'draft' } })
        fireEvent.click(screen.getByText('toggle'))
        fireEvent.click(screen.getByText('toggle'))
        expect(screen.getByRole('dialog', { name: 'Share' })).not.toHaveAttribute('data-leaving')
        expect(screen.getByLabelText('field')).toHaveValue('')
    })
})
