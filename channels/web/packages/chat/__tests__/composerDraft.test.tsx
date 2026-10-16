/**
 * Handing a refused message back to the composer (#240).
 *
 * A turn refused with `conversation_busy` never reached the server, so the text belongs back with
 * the writer. The hard part is not putting it back — it is not putting it back at a moment that
 * destroys what they are typing instead, which would be the same data loss this change exists to
 * prevent, moved one step later.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Composer } from '../src/components/Composer'

afterEach(cleanup)

const noop = () => {}
const textarea = () => screen.getByLabelText('Message the agent') as HTMLTextAreaElement

describe('Composer — taking a refused draft back', () => {
    it('puts a returned draft into an empty composer', () => {
        const onDraftRestored = vi.fn()
        const { rerender } = render(
            <Composer sendBlocked={false} onSend={noop} onStop={noop} onDraftRestored={onDraftRestored} />
        )
        expect(textarea().value).toBe('')

        rerender(
            <Composer
                sendBlocked={false}
                onSend={noop}
                onStop={noop}
                draft={{ text: 'hi' }}
                onDraftRestored={onDraftRestored}
            />
        )

        expect(textarea().value).toBe('hi')
        expect(screen.getByRole('button', { name: 'Send' })).not.toBeDisabled()
        expect(onDraftRestored).toHaveBeenCalled()
    })

    it('does not clobber text the writer is already typing', () => {
        const onDraftRestored = vi.fn()
        const { rerender } = render(
            <Composer sendBlocked={false} onSend={noop} onStop={noop} onDraftRestored={onDraftRestored} />
        )
        fireEvent.change(textarea(), { target: { value: 'typed ahead' } })

        rerender(
            <Composer
                sendBlocked={false}
                onSend={noop}
                onStop={noop}
                draft={{ text: 'the refused one' }}
                onDraftRestored={onDraftRestored}
            />
        )

        expect(textarea().value).toBe('typed ahead')
        expect(onDraftRestored).not.toHaveBeenCalled()

        // Not clobbering is only half the contract — the draft must still be *held*, or this test
        // would pass just as well against a Composer that ignores drafts entirely.
        rerender(
            <Composer
                sendBlocked={false}
                onSend={noop}
                onStop={noop}
                draft={{ text: 'the refused one' }}
                restoreNonce={1}
                onDraftRestored={onDraftRestored}
            />
        )
        expect(textarea().value).toBe('the refused one')
    })

    it('still does not land the held draft when the composer later goes empty', () => {
        // A composer goes empty most often because someone selected-all and started retyping.
        // Landing the old text under their cursor mid-keystroke is the same intrusion, one second
        // later — so a held draft comes back only when it is asked for.
        const props = {
            sendBlocked: false,
            onSend: noop,
            onStop: noop,
            draft: { text: 'the refused one' },
            onDraftRestored: noop,
        }
        const { rerender } = render(<Composer {...props} draft={null} />)
        fireEvent.change(textarea(), { target: { value: 'typed ahead' } })
        rerender(<Composer {...props} />)
        expect(textarea().value).toBe('typed ahead')

        fireEvent.change(textarea(), { target: { value: '' } })
        expect(textarea().value).toBe('')

        // …and it is held, not discarded: asking for it still brings it back.
        rerender(<Composer {...props} restoreNonce={1} />)
        expect(textarea().value).toBe('the refused one')
    })

    it('restores a held draft when the notice asks for it', () => {
        const props = {
            sendBlocked: false,
            onSend: noop,
            onStop: noop,
            draft: { text: 'the refused one' },
            onDraftRestored: noop,
        }
        const { rerender } = render(<Composer {...props} restoreNonce={0} />)
        fireEvent.change(textarea(), { target: { value: 'typed ahead' } })
        expect(textarea().value).toBe('typed ahead')

        rerender(<Composer {...props} restoreNonce={1} />) // the notice's "Restore it"

        expect(textarea().value).toBe('the refused one')
    })

    it('restores the attachments along with the text', () => {
        const attachments = [
            { name: 'a.png', mimeType: 'image/png', kind: 'image' as const, data: 'AAAA' },
        ]
        const { rerender } = render(<Composer sendBlocked={false} onSend={noop} onStop={noop} />)
        rerender(
            <Composer
                sendBlocked={false}
                onSend={noop}
                onStop={noop}
                draft={{ text: 'look', attachments }}
            />
        )
        expect(screen.getByText('a.png')).toBeInTheDocument()
    })

    it('stays uncontrolled when no draft is given', () => {
        // Every existing caller passes none of these props; their behaviour must be unchanged.
        const onSend = vi.fn()
        render(<Composer sendBlocked={false} onSend={onSend} onStop={noop} />)
        fireEvent.change(textarea(), { target: { value: 'hi' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send' }))
        expect(onSend).toHaveBeenCalledWith('hi', undefined)
        expect(textarea().value).toBe('')
    })
})
