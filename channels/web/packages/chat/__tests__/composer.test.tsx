import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { Composer } from '../src/components/Composer'

/**
 * The composer's shape: one round key that is Send or Stop depending on the run, and a drop
 * target that only exists where the server accepts uploads.
 */
describe('Composer', () => {
    it('sends via the round icon key and keeps its accessible name', () => {
        const onSend = vi.fn()
        render(<Composer streaming={false} onSend={onSend} onStop={() => {}} />)
        const send = screen.getByRole('button', { name: 'Send' })
        expect(send).toHaveAttribute('data-round')
        expect(send).toHaveAttribute('data-icon-only')
        expect(send).toBeDisabled()

        fireEvent.change(screen.getByLabelText('Message the agent'), {
            target: { value: 'hi' },
        })
        expect(send).not.toBeDisabled()
        fireEvent.click(send)
        expect(onSend).toHaveBeenCalledWith('hi', undefined)
    })

    it('swaps to Stop while streaming', () => {
        const onStop = vi.fn()
        // Scoped to this render's own container: the suite doesn't enable RTL auto-cleanup
        // (vitest `globals` is off), so `screen` would also see the previous test's DOM.
        const { container } = render(
            <Composer streaming onSend={() => {}} onStop={onStop} />
        )
        const ui = within(container)
        expect(ui.queryByRole('button', { name: 'Send' })).toBeNull()
        fireEvent.click(ui.getByRole('button', { name: 'Stop' }))
        expect(onStop).toHaveBeenCalled()
    })

    it('highlights on drag only when uploads are allowed', () => {
        const { container, rerender } = render(
            <Composer streaming={false} onSend={() => {}} onStop={() => {}} />
        )
        const form = () => container.querySelector('form')!
        const files = { types: ['Files'], files: [] }

        fireEvent.dragOver(form(), { dataTransfer: files })
        expect(form().className).not.toContain('bg-accent-soft')

        rerender(
            <Composer streaming={false} onSend={() => {}} onStop={() => {}} allowUploads />
        )
        fireEvent.dragOver(form(), { dataTransfer: files })
        expect(form().className).toContain('bg-accent-soft')
        fireEvent.dragLeave(form(), { relatedTarget: null })
        expect(form().className).not.toContain('bg-accent-soft')
    })
})
