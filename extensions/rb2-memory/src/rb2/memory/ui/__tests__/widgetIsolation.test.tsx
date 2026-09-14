import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '@ragbits/chat'
import plugin from '../src'
import { MemorySavedNotice } from '../src/MemorySavedNotice'

Element.prototype.scrollTo = () => {}

const json = (body: unknown) => new Response(JSON.stringify(body), {
    headers: { 'content-type': 'application/json' },
})

function network(enabled = true) {
    const writes: { url: string; token: string | undefined }[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input)
        if (url.endsWith('/api/config')) return json({ features: { memory: { enabled } } })
        if (url.includes('/api/conversations/')) return json({
            owned: true,
            permission: 'write',
            turns: [{
                user: { message_id: 'user', content: 'Remember these' },
                events: ['first', 'second'].map((id) => ({
                    type: 'CUSTOM', name: 'memory.saved',
                    value: { memory_id: id, summary: `Memory ${id}` },
                })),
            }],
        })
        if (url.includes('/api/memory?') && init?.method === 'DELETE') {
            writes.push({ url, token: (init.headers as Record<string, string>)?.Authorization })
            return new Response(null, { status: 204 })
        }
        throw new Error(`Unexpected request: ${url}`)
    }))
    return writes
}

function Widget({ origin, token }: { origin: string; token: string }) {
    return <ChatWidget url={`${origin}/agui`} apiUrl={origin} token={token}
        variant="embedded" conversationId="conversation" plugins={[plugin]} />
}

async function remove(container: HTMLElement, index: number) {
    const notices = await within(container).findAllByTestId('memory-saved-notice')
    fireEvent.click(within(notices[index]).getByRole('button', { name: 'Delete' }))
    await within(notices[index]).findByText('Removed')
}

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

describe('memory renderer services', () => {
    it.each(['first', 'second'])('keeps each widget client isolated when the %s widget unmounts', async (unmounted) => {
        const writes = network()
        const first = render(<Widget origin="https://first.test/prefix" token="first-token" />)
        const second = render(<Widget origin="https://second.test" token="second-token" />)
        await within(first.container).findAllByTestId('memory-saved-notice')
        await within(second.container).findAllByTestId('memory-saved-notice')
        expect(writes).toEqual([]) // Replaying a saved marker never mutates memory.
        await remove(first.container, 0)
        await remove(second.container, 0)
        const survivor = unmounted === 'first' ? second : first
        ;(unmounted === 'first' ? first : second).unmount()
        await remove(survivor.container, 1)
        expect(writes).toEqual([
            { url: 'https://first.test/prefix/api/memory?memory_id=first', token: 'Bearer first-token' },
            { url: 'https://second.test/api/memory?memory_id=first', token: 'Bearer second-token' },
            unmounted === 'first'
                ? { url: 'https://second.test/api/memory?memory_id=second', token: 'Bearer second-token' }
                : { url: 'https://first.test/prefix/api/memory?memory_id=second', token: 'Bearer first-token' },
        ])
    })

    it('uses the replacement credentials and origin after the host changes them', async () => {
        const writes = network()
        const widget = render(<Widget origin="https://old.test" token="old" />)
        await remove(widget.container, 0)
        widget.rerender(<Widget origin="https://new.test/prefix" token="new" />)
        await waitFor(() => expect(within(widget.container).queryByText('Removed')).toBeNull())
        await remove(widget.container, 0)
        expect(writes).toEqual([
            { url: 'https://old.test/api/memory?memory_id=first', token: 'Bearer old' },
            { url: 'https://new.test/prefix/api/memory?memory_id=first', token: 'Bearer new' },
        ])
    })

    it('keeps a replay readable without enabling a disabled feature', async () => {
        const writes = network(false)
        const widget = render(<Widget origin="https://disabled.test" token="token" />)
        const notices = await within(widget.container).findAllByTestId('memory-saved-notice')
        expect(within(notices[0]).getByText('Memory first')).toBeInTheDocument()
        expect(within(notices[0]).getByRole('button', { name: 'Delete' })).toBeDisabled()
        expect(writes).toEqual([])
    })

    it('renders a standalone notice without a client as read-only', () => {
        const notice = render(<MemorySavedNotice item={{ kind: 'custom', key: 'k', name: 'memory.saved',
            data: { memory_id: 'm', summary: 'Standalone memory' } }} />)
        expect(within(notice.container).getByText('Standalone memory')).toBeInTheDocument()
        expect(within(notice.container).getByRole('button', { name: 'Delete' })).toBeDisabled()
    })
})
