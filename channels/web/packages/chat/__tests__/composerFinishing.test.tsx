import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, within } from '@testing-library/react'
import { Composer } from '../src/components/Composer'

/**
 * The window between the turn ending and the server letting go of its stream.
 *
 * The turn has ended: there is nothing left to stop, and a Stop button there invites a click that
 * aborts only the server's own bookkeeping, on a turn the user watched finish seconds ago. Whether
 * a send is allowed is `sendBlocked`'s call — the widget lifts it once `RUN_FINISHED` has folded, and
 * keeps it for a turn that ended in an error.
 */
describe('Composer while the turn is being saved', () => {
    it('offers no Stop once the reply is complete', () => {
        const onStop = vi.fn()
        const { container } = render(
            <Composer sendBlocked finishing onSend={() => {}} onStop={onStop} />
        )
        expect(within(container).queryByRole('button', { name: 'Stop' })).toBeNull()
    })

    it('refuses to send while the run it would interrupt is still open', () => {
        const onSend = vi.fn()
        const { container } = render(
            <Composer sendBlocked finishing onSend={onSend} onStop={() => {}} />
        )
        const ui = within(container)
        fireEvent.change(ui.getByLabelText('Message the agent'), {
            target: { value: 'next question' },
        })
        const send = ui.getByRole('button', { name: 'Send' })
        expect(send).toBeDisabled()
        fireEvent.click(send)
        expect(onSend).not.toHaveBeenCalled()
    })

    it('sends once the reply is finished even though its stream is open', () => {
        const onSend = vi.fn()
        const { container } = render(
            <Composer sendBlocked={false} finishing onSend={onSend} onStop={() => {}} />
        )
        const ui = within(container)
        fireEvent.change(ui.getByLabelText('Message the agent'), {
            target: { value: 'next question' },
        })
        fireEvent.click(ui.getByRole('button', { name: 'Send' }))
        expect(onSend).toHaveBeenCalledWith('next question', undefined)
    })

    it('keeps Stop for a run that is actually still running', () => {
        const onStop = vi.fn()
        const { container } = render(
            <Composer sendBlocked onSend={() => {}} onStop={onStop} />
        )
        fireEvent.click(within(container).getByRole('button', { name: 'Stop' }))
        expect(onStop).toHaveBeenCalled()
    })

    it('is back to normal once the run is over', () => {
        const { container } = render(
            <Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} />
        )
        const ui = within(container)
        fireEvent.change(ui.getByLabelText('Message the agent'), {
            target: { value: 'hi' },
        })
        expect(ui.getByRole('button', { name: 'Send' })).not.toBeDisabled()
    })
})
