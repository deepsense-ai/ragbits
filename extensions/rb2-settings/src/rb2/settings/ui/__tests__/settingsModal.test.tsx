import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore } from '@ragbits/agui'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import plugin from '../src/index'
import { parseSettingsConfig } from '../src/schema'
import { SettingsModal } from '../src/SettingsModal'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
})

const FORM = {
    form: {
        properties: {
            tone: { type: 'string', title: 'Tone' },
            verbose: { type: 'boolean', title: 'Verbose' },
        },
    },
}

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

describe('SettingsModal', () => {
    it('is a centred modal surface labelled Settings that holds the modal claim while open', () => {
        const shell = new ShellSurfaces()
        const form = parseSettingsConfig(FORM)!
        const { rerender } = render(
            <SettingsModal shell={shell} open form={form} saved={{ tone: 'dry' }} onSave={vi.fn()} onClose={vi.fn()} />
        )
        const dialog = screen.getByRole('dialog', { name: 'Settings' })
        expect(dialog.parentElement).toHaveAttribute('data-surface', 'modal')
        expect(shell.current('modal')).toBe('settings.form')
        expect(screen.getByLabelText('Tone')).toHaveValue('dry')
        expect(screen.getByLabelText('Tone')).toHaveFocus()

        rerender(<SettingsModal shell={shell} open={false} form={form} saved={{}} onSave={vi.fn()} onClose={vi.fn()} />)
        expect(screen.queryByRole('dialog')).toBeNull()
        expect(shell.current('modal')).toBeNull()
    })

    it('keeps the standalone API: open while mounted with no shell, focus back to the opener on unmount', () => {
        const opener = document.createElement('button')
        document.body.appendChild(opener)
        opener.focus()
        const onClose = vi.fn()
        const { unmount } = render(<SettingsModal form={parseSettingsConfig(FORM)!} saved={{}} onSave={vi.fn()} onClose={onClose} />)
        expect(screen.getByRole('dialog', { name: 'Settings' })).toBeInTheDocument()
        expect(screen.getByLabelText('Tone')).toHaveFocus()
        fireEvent.keyDown(screen.getByLabelText('Tone'), { key: 'Escape' })
        expect(onClose).toHaveBeenCalledTimes(1)
        unmount()
        expect(opener).toHaveFocus()
    })

    it('says it is loading instead of seeding the form from defaults', () => {
        const shell = new ShellSurfaces()
        render(
            <SettingsModal shell={shell} open loading form={parseSettingsConfig(FORM)!} saved={{}} onSave={vi.fn()} onClose={vi.fn()} />
        )
        expect(screen.getByRole('status')).toHaveTextContent('Loading your settings')
        expect(screen.queryByLabelText('Tone')).toBeNull()
        expect(screen.queryByRole('button', { name: 'Save' })).toBeNull()
    })
})

describe('settings plugin', () => {
    const context = (): ChatPluginUiContext => {
        // The entry is a workspace entry: the rail foot here, never the header row.
        const rail = document.createElement('div')
        document.body.appendChild(rail)
        return {
            apiUrl: 'http://api.test',
            variant: 'embedded',
            store: new ChatStore({ url: 'http://api.test/agui' }),
            uiConfig: {} as ChatPluginUiContext['uiConfig'],
            scopes: null,
            featureConfig: FORM,
            readOnly: false,
            sharedWithMe: false,
            openedConversation: null,
            slots: { headerActions: null, headerCenter: null, sidebar: rail, menu: null, composerAbove: null, dock: null },
            setFeedback: () => {},
            setSlashCommands: () => {},
            onAuthError: vi.fn(),
            shell: new ShellSurfaces(),
            openConversation: vi.fn(async () => false),
        } as ChatPluginUiContext
    }
    const Ui = plugin.Ui!

    it('opened before the read settles, waits in the widget-scoped modal, then focuses the loaded form', async () => {
        let resolveRead!: (response: Response) => void
        const fetchMock = vi.fn((_url: string, init?: RequestInit) =>
            init?.method === 'PUT' ? Promise.resolve(json({})) : new Promise<Response>((resolve) => (resolveRead = resolve))
        )
        vi.stubGlobal('fetch', fetchMock)
        const ctx = context()
        render(
            <div data-testid="widget-root" className="relative">
                <Ui ctx={ctx} />
            </div>
        )
        const gear = screen.getByRole('button', { name: 'Settings' })
        gear.focus()
        fireEvent.click(gear)

        const dialog = screen.getByRole('dialog', { name: 'Settings' })
        // The loading state used to be a `fixed` overlay over the whole page, escaping an embedded widget.
        expect(screen.getByTestId('widget-root').contains(dialog)).toBe(true)
        expect(dialog.parentElement).toHaveClass('absolute')
        expect(screen.getByRole('status')).toHaveTextContent('Loading')

        await act(async () => resolveRead(json({ values: { tone: 'dry', verbose: true } })))
        expect(await screen.findByLabelText('Tone')).toHaveValue('dry')
        expect(screen.getByLabelText('Tone')).toHaveFocus()

        fireEvent.change(screen.getByLabelText('Tone'), { target: { value: 'warm' } })
        fireEvent.click(screen.getByRole('button', { name: 'Save' }))
        await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
        const put = fetchMock.mock.calls.find(([, init]) => init?.method === 'PUT')!
        expect(JSON.parse(String(put[1]!.body))).toEqual({ values: { tone: 'warm', verbose: true } })
        await waitFor(() => expect(gear).toHaveFocus())
    })

    it('keeps typed values and shows the reason when a save fails', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (_url: string, init?: RequestInit) =>
                init?.method === 'PUT' ? json({ detail: 'tone must be short' }, 422) : json({ values: {} })
            )
        )
        render(<Ui ctx={context()} />)
        await waitFor(() => expect(screen.getByRole('button', { name: 'Settings' })).toBeInTheDocument())
        // Let the initial read settle so the form (not the loading line) mounts.
        await act(async () => {})
        fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
        fireEvent.change(await screen.findByLabelText('Tone'), { target: { value: 'unsaved words' } })
        fireEvent.click(screen.getByRole('button', { name: 'Save' }))
        expect(await screen.findByRole('alert')).toHaveTextContent('tone must be short')
        expect(screen.getByLabelText('Tone')).toHaveValue('unsaved words')
        expect(screen.getByRole('dialog', { name: 'Settings' })).toBeInTheDocument()
    })

    it('Esc discards unsaved edits: reopening seeds the form from what is stored', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ values: { tone: 'dry' } })))
        render(<Ui ctx={context()} />)
        await act(async () => {})
        fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
        fireEvent.change(await screen.findByLabelText('Tone'), { target: { value: 'never saved' } })
        fireEvent.keyDown(screen.getByLabelText('Tone'), { key: 'Escape' })
        expect(screen.queryByRole('dialog')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
        expect(await screen.findByLabelText('Tone')).toHaveValue('dry')
    })

    it('another plugin’s modal takes the slot; a drawer only stacks over it', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ values: {} })))
        const ctx = context()
        render(<Ui ctx={ctx} />)
        await act(async () => {})
        fireEvent.click(screen.getByRole('button', { name: 'Settings' }))
        expect(await screen.findByRole('dialog', { name: 'Settings' })).toBeInTheDocument()

        let releaseDrawer!: () => void
        act(() => {
            releaseDrawer = ctx.shell.claim('drawer', 'bugreports.form', () => {})
        })
        expect(screen.getByRole('dialog', { name: 'Settings' })).toBeInTheDocument()
        act(() => releaseDrawer())

        act(() => {
            ctx.shell.claim('modal', 'shares.modal', () => {})
        })
        expect(screen.queryByRole('dialog', { name: 'Settings' })).toBeNull()
    })
})
