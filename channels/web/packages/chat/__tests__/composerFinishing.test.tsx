import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, within } from '@testing-library/react'
import { Composer } from '../src/components/Composer'

/**
 * The window between the reply completing and the server letting go of the conversation.
 *
 * The run is still open, so sending is still refused server-side (`conversation_busy`) and the
 * composer has to stay disabled. But the reply has finished: there is nothing left to stop, and
 * a Stop button there invites a click that aborts only the server's own bookkeeping, on a turn
 * the user watched finish seconds ago.
 */
describe('Composer while the turn is being saved', () => {
    it('offers no Stop once the reply is complete', () => {
        const onStop = vi.fn()
        const { container } = render(
            <Composer streaming finishing onSend={() => {}} onStop={onStop} />
        )
        expect(within(container).queryByRole('button', { name: 'Stop' })).toBeNull()
    })

    it('still refuses to send, because the server still would', () => {
        const onSend = vi.fn()
        const { container } = render(
            <Composer streaming finishing onSend={onSend} onStop={() => {}} />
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

    it('keeps Stop for a run that is actually still running', () => {
        const onStop = vi.fn()
        const { container } = render(
            <Composer streaming onSend={() => {}} onStop={onStop} />
        )
        fireEvent.click(within(container).getByRole('button', { name: 'Stop' }))
        expect(onStop).toHaveBeenCalled()
    })

    it('is back to normal once the run is over', () => {
        const { container } = render(
            <Composer streaming={false} onSend={() => {}} onStop={() => {}} />
        )
        const ui = within(container)
        fireEvent.change(ui.getByLabelText('Message the agent'), {
            target: { value: 'hi' },
        })
        expect(ui.getByRole('button', { name: 'Send' })).not.toBeDisabled()
    })
})
