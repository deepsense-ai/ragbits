import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'
import type { DocumentSourceItem } from '@ragbits/agui'
import { DocumentSourcePanel, type DocumentSourceContext, type DocumentSourceRenderer } from '../src/components/DocumentSourcePanel'
import { ShellSurfaces } from '../src/extension/surfaces'

afterEach(cleanup)
const source: DocumentSourceItem = { kind: 'document_source', key: 'source:a1:d1', id: 'd1', messageId: 'a1', title: 'Handbook' }
const shell = () => new ShellSurfaces()

it('loads only on mount, shows returned content, and supplies request context', async () => {
    const load = vi.fn(async () => <p>Document content</p>)
    render(<DocumentSourcePanel source={source} renderDocumentSource={load} shell={shell()} apiUrl="/agent" authHeaders={{ Authorization: 'Bearer test' }} onClose={() => {}} />)
    expect(screen.getByRole('status')).toHaveTextContent('Loading document')
    expect(await screen.findByText('Document content')).toBeTruthy()
    expect(load).toHaveBeenCalledExactlyOnceWith(source, expect.objectContaining({ apiUrl: '/agent', authHeaders: { Authorization: 'Bearer test' }, signal: expect.any(AbortSignal) }))
})

it('catches a synchronous failure and retries', async () => {
    const load = vi.fn().mockImplementationOnce(() => { throw new Error('failed') }).mockResolvedValue(<p>Recovered</p>)
    render(<DocumentSourcePanel source={source} renderDocumentSource={load} shell={shell()} apiUrl="" onClose={() => {}} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Recovered')).toBeTruthy()
    expect(load).toHaveBeenCalledTimes(2)
    expect(load.mock.calls[0][1].signal.aborted).toBe(true)
})

it('aborts replaced and unmounted loads and ignores results from a loader that ignores cancellation', async () => {
    let resolveFirst!: (content: ReactNode) => void
    let signal!: AbortSignal
    const load = vi.fn((_source: DocumentSourceItem, context: DocumentSourceContext) => {
        signal = context.signal
        return new Promise<ReactNode>((resolve) => { resolveFirst = resolve })
    })
    const shared = shell()
    const props = { shell: shared, apiUrl: '', onClose: () => {} }
    const view = render(<DocumentSourcePanel {...props} source={source} renderDocumentSource={load} />)
    const firstSignal = signal
    const next = vi.fn<DocumentSourceRenderer>(async () => <p>Second document</p>)
    view.rerender(<DocumentSourcePanel {...props} source={{ ...source, id: 'd2' }} renderDocumentSource={next} />)
    expect(firstSignal.aborted).toBe(true)
    await screen.findByText('Second document')
    await act(async () => resolveFirst(<p>Stale content</p>))
    expect(screen.queryByText('Stale content')).toBeNull()
    view.unmount()
    expect(next.mock.calls[0][1].signal.aborted).toBe(true)
})

it('does not reload when only the host callback identity changes', async () => {
    const load = vi.fn(async () => <p>Content</p>)
    const props = { source, shell: shell(), apiUrl: '', onClose: () => {} }
    const view = render(<DocumentSourcePanel {...props} renderDocumentSource={load} />)
    await screen.findByText('Content')
    const replacement = vi.fn(async () => <p>Unrequested</p>)
    view.rerender(<DocumentSourcePanel {...props} renderDocumentSource={replacement} />)
    expect(replacement).not.toHaveBeenCalled()
})
