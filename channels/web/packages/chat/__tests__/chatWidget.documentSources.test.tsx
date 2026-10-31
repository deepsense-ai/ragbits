import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'
import type { LogEntry } from '@ragbits/agui'
import { ChatWidget } from '../src/ChatWidget'
import type { ChatPluginUiContext, ChatPlugin } from '../src/plugins'
import type { DocumentSourceRenderer } from '../src/components/DocumentSourcePanel'

Element.prototype.scrollTo = () => {}
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const transcript: LogEntry[] = [
    { type: 'USER_MESSAGE', id: 'u1', content: 'Question' },
    { type: 'RUN_STARTED', threadId: 't1', runId: 'r1' },
    { type: 'TEXT_MESSAGE_START', messageId: 'a1' },
    { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a1', delta: 'The answer' },
    { type: 'TEXT_MESSAGE_END', messageId: 'a1' },
    { type: 'CUSTOM', name: 'ragbits.document_source', value: { id: 'd1', messageId: 'a1', title: 'Handbook' } },
    { type: 'RUN_FINISHED', threadId: 't1', runId: 'r1' },
]

async function widget(renderDocumentSource?: DocumentSourceRenderer) {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { headers: { 'content-type': 'application/json' } })))
    let context!: ChatPluginUiContext
    const plugin: ChatPlugin = { name: 'inspect', Ui: ({ ctx }) => { context = ctx; return null } }
    render(<ChatWidget url="/agui" variant="embedded" plugins={[plugin]} renderDocumentSource={renderDocumentSource} />)
    await screen.findByRole('textbox')
    await act(async () => context.store.loadLog(transcript))
    return () => context
}

it('opens a source on demand, displays custom content and returns focus on Escape', async () => {
    const load = vi.fn<DocumentSourceRenderer>(async () => <article>Full document</article>)
    await widget(load)
    expect(load).not.toHaveBeenCalled()
    const trigger = screen.getByRole('button', { name: 'Handbook' })
    trigger.focus()
    fireEvent.click(trigger)
    expect(await within(screen.getByRole('dialog', { name: 'Handbook' })).findByText('Full document')).toBeTruthy()
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(trigger).toHaveFocus()
    expect(load.mock.calls[0][1].signal.aborted).toBe(true)
})

it('cancels a pending load when the conversation changes and ignores its late result', async () => {
    let resolve!: (node: ReactNode) => void
    const load = vi.fn<DocumentSourceRenderer>(() => new Promise((done) => { resolve = done }))
    const context = await widget(load)
    fireEvent.click(screen.getByRole('button', { name: 'Handbook' }))
    expect(screen.getByRole('status')).toHaveTextContent('Loading document')
    await act(async () => context().store.loadLog([{ type: 'USER_MESSAGE', id: 'new', content: 'New conversation' }]))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(load.mock.calls[0][1].signal.aborted).toBe(true)
    await act(async () => resolve(<p>Old document</p>))
    expect(screen.queryByText('Old document')).toBeNull()
})

it('shows a source label without an inactive button when the host supplies no viewer', async () => {
    await widget()
    expect(screen.getByText('Handbook')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Handbook' })).toBeNull()
})
