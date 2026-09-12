import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
    BugReportModal,
    type BugReportDraft,
} from '../src/BugReportModal'

afterEach(cleanup)

const KINDS = ['bug', 'feedback']

const draftFor = (conversationId: string | null): BugReportDraft => ({
    conversationId,
    runId: null,
})

function open(
    draft: BugReportDraft = draftFor('c1'),
    onSubmit = vi.fn().mockResolvedValue(undefined),
    onClose = vi.fn()
) {
    render(
        <BugReportModal
            draft={draft}
            kinds={KINDS}
            onSubmit={onSubmit}
            onClose={onClose}
        />
    )
    return { onSubmit, onClose }
}

/** The report's free-text field — the modal's one textbox, whatever the kind's placeholder. */
const describeIt = () => screen.getByRole('textbox')

describe('BugReportModal', () => {
    it('sends the description, the chosen kind, and the consent', async () => {
        const { onSubmit } = open()

        fireEvent.click(screen.getByRole('button', { name: /Feedback/ }))
        fireEvent.change(describeIt(), {
            target: { value: '  add markdown export  ' },
        })
        fireEvent.click(screen.getByRole('button', { name: 'Send report' }))

        await waitFor(() =>
            expect(onSubmit).toHaveBeenCalledWith({
                kind: 'feedback',
                description: 'add markdown export',
                includeConversation: true, // defaults on when there IS a conversation
            })
        )
    })

    it('defaults to a bug report', async () => {
        const { onSubmit } = open()
        fireEvent.change(describeIt(), { target: { value: 'it crashed' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send report' }))

        await waitFor(() =>
            expect(onSubmit).toHaveBeenCalledWith(
                expect.objectContaining({ kind: 'bug' })
            )
        )
    })

    it('offers no consent checkbox when there is no conversation to consent to', () => {
        open(draftFor(null))
        expect(screen.queryByRole('checkbox')).toBeNull()
    })

    it('refuses to send an empty report', () => {
        const { onSubmit } = open()
        expect(
            screen.getByRole('button', { name: 'Send report' })
        ).toBeDisabled()

        fireEvent.change(describeIt(), { target: { value: '   ' } })
        expect(
            screen.getByRole('button', { name: 'Send report' })
        ).toBeDisabled()
        expect(onSubmit).not.toHaveBeenCalled()
    })

    it('acknowledges the report rather than just vanishing', async () => {
        open()
        fireEvent.change(describeIt(), { target: { value: 'broken' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send report' }))

        expect(await screen.findByRole('status')).toHaveTextContent(/Thanks/)
    })

    it('keeps the text on the screen when sending fails', async () => {
        const failing = vi.fn().mockRejectedValue(new Error('offline'))
        const { onClose } = open(draftFor('c1'), failing)

        fireEvent.change(describeIt(), { target: { value: 'my long report' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send report' }))

        // A report that silently vanished is worse than one that says it failed — and retyping it
        // is the last thing an already-annoyed user wants to do.
        expect(await screen.findByRole('alert')).toBeInTheDocument()
        expect(describeIt()).toHaveValue('my long report')
        expect(onClose).not.toHaveBeenCalled()
    })

    it('prints the application’s consent wording and honours its default', () => {
        render(
            <BugReportModal
                draft={draftFor('c1')}
                kinds={KINDS}
                consentLabel="I confirm nothing here is confidential."
                defaultIncludeConversation={false}
                onSubmit={vi.fn()}
                onClose={vi.fn()}
            />
        )
        const consent = screen.getByRole('checkbox', { name: 'I confirm nothing here is confidential.' })
        expect(consent).not.toBeChecked()
    })

    it('links the tracker issue a delivery opened, and keeps the link on screen', async () => {
        vi.useFakeTimers()
        try {
            const onClose = vi.fn()
            open(draftFor('c1'), vi.fn().mockResolvedValue({ externalRef: 'https://github.com/acme/app/issues/12' }), onClose)
            fireEvent.change(describeIt(), { target: { value: 'broken' } })
            fireEvent.click(screen.getByRole('button', { name: 'Send report' }))
            await vi.waitFor(() => expect(screen.getByRole('status')).toBeInTheDocument())
            const link = screen.getByRole('link', { name: /View the issue/ })
            expect(link).toHaveAttribute('href', 'https://github.com/acme/app/issues/12')
            await vi.advanceTimersByTimeAsync(3000)
            expect(onClose).not.toHaveBeenCalled()
        } finally {
            vi.useRealTimers()
        }
    })

    it('never follows a tracker link that is not http(s)', async () => {
        open(draftFor(null), vi.fn().mockResolvedValue({ externalRef: 'javascript:alert(1)' }))
        fireEvent.change(describeIt(), { target: { value: 'broken' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send report' }))
        expect(await screen.findByRole('status')).toBeInTheDocument()
        expect(screen.queryByRole('link')).toBeNull()
    })

    it('closes on Escape', () => {
        const { onClose } = open()
        fireEvent.keyDown(document, { key: 'Escape' })
        expect(onClose).toHaveBeenCalled()
    })
})
