import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurface, ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import {
    BugReportDrawer,
    BugReportModal,
    type BugReportDraft,
} from '../src/BugReportModal'
import plugin from '../src/index'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
})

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
        <BugReportDrawer
            shell={new ShellSurfaces()}
            draft={draft}
            kinds={KINDS}
            onSubmit={onSubmit}
            onClose={onClose}
        />
    )
    return { onSubmit, onClose }
}

/** The report's free-text field — the form's one textbox, whatever the kind's placeholder. */
const describeIt = () => screen.getByLabelText('Description')

describe('BugReportDrawer', () => {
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
            <BugReportDrawer
                shell={new ShellSurfaces()}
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

    it('keeps the standalone BugReportModal API: open while mounted, centred, no shell required', () => {
        const opener = document.createElement('button')
        document.body.appendChild(opener)
        opener.focus()
        const onClose = vi.fn()
        const { unmount } = render(<BugReportModal draft={draftFor('c1')} kinds={KINDS} onSubmit={vi.fn()} onClose={onClose} />)
        const dialog = screen.getByRole('dialog', { name: 'Report a bug or share feedback' })
        expect(dialog.parentElement).toHaveAttribute('data-surface', 'modal')
        expect(describeIt()).toHaveFocus()
        fireEvent.keyDown(describeIt(), { key: 'Escape' })
        expect(onClose).toHaveBeenCalledTimes(1)
        unmount()
        expect(opener).toHaveFocus()
    })

    it('renders nothing while there is no draft', () => {
        const shell = new ShellSurfaces()
        render(<BugReportDrawer shell={shell} draft={null} kinds={KINDS} onSubmit={vi.fn()} onClose={vi.fn()} />)
        expect(screen.queryByRole('dialog')).toBeNull()
        expect(shell.current('drawer')).toBeNull()
    })
})

describe('bugreports plugin', () => {
    const context = (): ChatPluginUiContext => {
        const header = document.createElement('div')
        document.body.appendChild(header)
        const store = new ChatStore({ url: 'http://api.test/agui' })
        return {
            apiUrl: 'http://api.test',
            variant: 'embedded',
            store,
            uiConfig: {} as ChatPluginUiContext['uiConfig'],
            featureConfig: { enabled: true, kinds: ['bug', 'feedback'] },
            readOnly: false,
            sharedWithMe: false,
            openedConversation: null,
            slots: { headerActions: header, headerCenter: null, sidebar: null, menu: null, composerAbove: null },
            setFeedback: () => {},
            setSlashCommands: () => {},
            onAuthError: vi.fn(),
            shell: new ShellSurfaces(),
            openConversation: vi.fn(async () => false),
        } as ChatPluginUiContext
    }
    const Ui = plugin.Ui!

    it('opens the report as a drawer inside the widget, focused on the description, and gives focus back', () => {
        const ctx = context()
        render(
            <div data-testid="widget-root" className="relative">
                <Ui ctx={ctx} />
            </div>
        )
        const opener = screen.getByRole('button', { name: 'Report a problem' })
        opener.focus()
        fireEvent.click(opener)

        const drawer = screen.getByRole('dialog', { name: 'Report a bug or share feedback' })
        // Scoped to the widget root, never a fixed overlay over an embedding page.
        expect(screen.getByTestId('widget-root').contains(drawer)).toBe(true)
        expect(drawer.parentElement).toHaveAttribute('data-surface', 'drawer')
        expect(drawer.parentElement).toHaveClass('absolute')
        expect(ctx.shell.current('drawer')).toBe('bugreports.form')
        // The form's own choice of first field wins over the shell's first control (the kind toggle).
        expect(describeIt()).toHaveFocus()

        fireEvent.keyDown(describeIt(), { key: 'Escape' })
        expect(screen.queryByRole('dialog')).toBeNull()
        expect(ctx.shell.current('drawer')).toBeNull()
        expect(opener).toHaveFocus()
    })

    it('stacks over another feature’s panel: Esc closes the report alone, the panel keeps its state', () => {
        const ctx = context()
        function Panel() {
            const [open, setOpen] = useState(true)
            return (
                <ShellSurface shell={ctx.shell} kind="panel" id="memory.panel" open={open} onClose={() => setOpen(false)} title="Memory">
                    <input aria-label="Memory filter" />
                </ShellSurface>
            )
        }
        render(
            <div className="relative">
                <Panel />
                <Ui ctx={ctx} />
            </div>
        )
        fireEvent.change(screen.getByLabelText('Memory filter'), { target: { value: 'kept' } })
        fireEvent.click(screen.getByRole('button', { name: 'Report a problem' }))
        fireEvent.change(describeIt(), { target: { value: 'half-written' } })

        fireEvent.keyDown(describeIt(), { key: 'Escape' })
        expect(screen.queryByRole('dialog', { name: /Report a bug/ })).toBeNull()
        expect(screen.getByRole('dialog', { name: 'Memory' })).toBeInTheDocument()
        expect(screen.getByLabelText('Memory filter')).toHaveValue('kept')
        // Focus returns to where the report was opened from — inside the panel still showing.
        expect(screen.getByLabelText('Memory filter')).toHaveFocus()
    })

    it('a second drawer claim closes the report', () => {
        const ctx = context()
        render(<Ui ctx={ctx} />)
        fireEvent.click(screen.getByRole('button', { name: 'Report a problem' }))
        expect(screen.getByRole('dialog')).toBeInTheDocument()
        act(() => {
            ctx.shell.claim('drawer', 'skills.editor', () => {})
        })
        expect(screen.queryByRole('dialog')).toBeNull()
    })

    it('snapshots the open conversation into the submitted report', async () => {
        const ctx = context()
        const fetchMock = vi.fn(async () => new Response(JSON.stringify({ id: 1 }), { status: 200, headers: { 'content-type': 'application/json' } }))
        vi.stubGlobal('fetch', fetchMock)
        vi.spyOn(ctx.store, 'getState').mockReturnValue({ conversation: { threadId: 'c9', runId: 'r1' } } as ReturnType<ChatStore['getState']>)
        render(<Ui ctx={ctx} />)
        fireEvent.click(screen.getByRole('button', { name: 'Report a problem' }))
        fireEvent.change(describeIt(), { target: { value: 'broken' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send report' }))
        expect(await screen.findByRole('status')).toHaveTextContent(/Thanks/)
        const body = JSON.parse(String((fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].body))
        expect(body).toMatchObject({ kind: 'bug', description: 'broken', conversation_id: 'c9', include_conversation: true })
    })
})
