import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { HistoryClient } from '@ragbits/agui'
import { HistoryPanel } from '../src/components/HistoryPanel'

afterEach(cleanup)

function fakeClient(): HistoryClient {
    return {
        list: async () => [
            {
                conversationId: 'c1',
                title: 'Tokyo trip',
                sdk: 'stub',
                status: 'active',
                createdAt: null,
                updatedAt: null,
                owned: true,
                sharedBy: null,
            },
        ],
        load: async () => [],
        delete: vi.fn(async () => undefined),
    } as unknown as HistoryClient
}

function deferred<T>() {
    let resolve!: (value: T) => void
    let reject!: (reason?: unknown) => void
    const promise = new Promise<T>((res, rej) => {
        resolve = res
        reject = rej
    })
    return { promise, resolve, reject }
}

function renderPanel(overrides: Partial<Parameters<typeof HistoryPanel>[0]> = {}) {
    const props = {
        client: fakeClient(),
        activeId: null,
        onOpen: vi.fn(async () => undefined),
        onNew: vi.fn(),
        onDeleted: vi.fn(),
        onDone: vi.fn(),
        ...overrides,
    }
    const view = render(<HistoryPanel {...props} />)
    return { props, view }
}

describe('HistoryPanel — the panel closes only after the conversation actually loaded', () => {
    it('stays open (busy) while the load is in flight, closes on success', async () => {
        const load = deferred<void>()
        const { props, view } = renderPanel({ onOpen: vi.fn(() => load.promise) })

        fireEvent.click(await screen.findByText('Tokyo trip'))
        expect(props.onOpen).toHaveBeenCalledWith('c1')
        expect(props.onDone).not.toHaveBeenCalled() // still loading: don't strand the user
        expect(view.container.firstElementChild).toHaveAttribute('aria-busy', 'true')

        load.resolve()
        await waitFor(() => expect(props.onDone).toHaveBeenCalledTimes(1))
    })

    it('a failed load keeps the panel open and shows the error', async () => {
        const { props } = renderPanel({
            onOpen: vi.fn(async () => {
                throw new Error('HTTP 500')
            }),
        })

        fireEvent.click(await screen.findByText('Tokyo trip'))

        await screen.findByText(/could not open the conversation: HTTP 500/i)
        expect(props.onDone).not.toHaveBeenCalled()
        expect(screen.getByText('Tokyo trip')).toBeInTheDocument() // list still there to retry
    })

    it('stays open when the controller reports a failed or superseded selection', async () => {
        const { props, view } = renderPanel({ onOpen: vi.fn(async () => false) })
        fireEvent.click(await screen.findByText('Tokyo trip'))
        await waitFor(() => expect(view.container.firstElementChild).not.toHaveAttribute('aria-busy'))
        expect(props.onDone).not.toHaveBeenCalled()
    })

    it('ignores a second tap while the first load is in flight', async () => {
        const load = deferred<void>()
        const { props } = renderPanel({ onOpen: vi.fn(() => load.promise) })

        const item = await screen.findByText('Tokyo trip')
        fireEvent.click(item)
        fireEvent.click(item)
        expect(props.onOpen).toHaveBeenCalledTimes(1)

        load.resolve()
        await waitFor(() => expect(props.onDone).toHaveBeenCalledTimes(1))
    })

    it('starting a new conversation closes the panel synchronously', async () => {
        const { props } = renderPanel()
        await screen.findByText('Tokyo trip')
        fireEvent.click(screen.getByRole('button', { name: '+ New' }))
        expect(props.onNew).toHaveBeenCalled()
        expect(props.onDone).toHaveBeenCalled()
    })

    it('deleting keeps the panel open — clearing several chats in a row is the common case', async () => {
        const { props } = renderPanel()
        await screen.findByText('Tokyo trip')
        fireEvent.click(screen.getByRole('button', { name: 'Actions for Tokyo trip' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Delete Tokyo trip' }))
        fireEvent.click(screen.getByRole('menuitem', { name: /confirm deleting/i }))
        await waitFor(() => expect(props.onDeleted).toHaveBeenCalledWith('c1'))
        expect(props.onDone).not.toHaveBeenCalled()
    })

    it('renaming is available and keeps the panel open, like deleting', async () => {
        const client = fakeClient()
        ;(client as { rename?: unknown }).rename = vi.fn(async () => ({
            title: 'Osaka trip',
        }))
        const onRenamed = vi.fn()
        const { props } = renderPanel({ client, onRenamed })

        await screen.findByText('Tokyo trip')
        fireEvent.click(screen.getByRole('button', { name: 'Actions for Tokyo trip' }))
        fireEvent.click(screen.getByRole('menuitem', { name: 'Rename Tokyo trip' }))
        fireEvent.change(screen.getByRole('textbox'), {
            target: { value: 'Osaka trip' },
        })
        fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter' })

        await waitFor(() => expect(onRenamed).toHaveBeenCalledWith('c1', 'Osaka trip'))
        expect(props.onDone).not.toHaveBeenCalled() // still browsing — a rename is not a pick
        expect(screen.getByText('Osaka trip')).toBeInTheDocument()
    })

    it('carries the touch-first presentation contract class (actions visible without hover)', async () => {
        const { view } = renderPanel()
        await screen.findByText('Tokyo trip')
        // base.css keys the always-visible actions trigger on this class:
        // .agui-history-panel .agui-sidebar-menu-button { opacity: 1 }
        expect(view.container.querySelector('.agui-history-panel')).not.toBeNull()
    })

    it('writes on a shared row who shared it and whether it can be replied to', async () => {
        // The regression this panel is the reason for. It renders the rail's list full-width on a
        // touch device, and the subtitle had moved into a hover tip — so the one surface with room
        // to print it and no way to hover was the surface that lost it.
        const shared = {
            conversationId: 'c2',
            title: 'Alice’s plan',
            sdk: 'stub',
            status: 'active',
            createdAt: null,
            updatedAt: null,
            owned: false,
            sharedBy: 'alice',
            permission: 'write',
            unseen: false,
        }
        const client = {
            list: async () => [shared],
            load: async () => [],
            delete: vi.fn(async () => undefined),
        } as unknown as HistoryClient

        renderPanel({ client })

        expect(
            await screen.findByText('shared by alice · you can reply')
        ).toBeInTheDocument()
        // Nothing was hovered, and nothing needed to be.
        expect(screen.queryByRole('tooltip')).toBeNull()
    })
})
