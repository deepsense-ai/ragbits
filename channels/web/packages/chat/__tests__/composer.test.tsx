import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { Composer } from '../src/components/Composer'

/**
 * The composer's shape: one round key that is Send or Stop depending on the run, and a drop
 * target that only exists where the server accepts uploads.
 */
describe('Composer', () => {
    it('sends via the icon key and keeps its accessible name', () => {
        const onSend = vi.fn()
        render(<Composer sendBlocked={false} onSend={onSend} onStop={() => {}} />)
        const send = screen.getByRole('button', { name: 'Send' })
        expect(send).toHaveAttribute('data-icon-only')
        expect(send).toBeDisabled()

        fireEvent.change(screen.getByLabelText('Message the agent'), {
            target: { value: 'hi' },
        })
        expect(send).not.toBeDisabled()
        fireEvent.click(send)
        expect(onSend).toHaveBeenCalledWith('hi', undefined)
    })

    it('swaps to Stop while streaming', () => {
        const onStop = vi.fn()
        // Scoped to this render's own container: the suite doesn't enable RTL auto-cleanup
        // (vitest `globals` is off), so `screen` would also see the previous test's DOM.
        const { container } = render(
            <Composer sendBlocked onSend={() => {}} onStop={onStop} />
        )
        const ui = within(container)
        expect(ui.queryByRole('button', { name: 'Send' })).toBeNull()
        fireEvent.click(ui.getByRole('button', { name: 'Stop' }))
        expect(onStop).toHaveBeenCalled()
    })

    it('highlights on drag only when uploads are allowed', () => {
        const { container, rerender } = render(
            <Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} />
        )
        const form = () => container.querySelector('form')!
        const files = { types: ['Files'], files: [] }

        fireEvent.dragOver(form(), { dataTransfer: files })
        expect(form().className).not.toContain('bg-accent-soft')

        rerender(
            <Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} allowUploads />
        )
        fireEvent.dragOver(form(), { dataTransfer: files })
        expect(form().className).toContain('bg-accent-soft')
        fireEvent.dragLeave(form(), { relatedTarget: null })
        expect(form().className).not.toContain('bg-accent-soft')
    })
})

it('uses server limits, previews images, and sends accepted files only after reads complete', async () => {
    const onSend = vi.fn()
    const { container } = render(<Composer sendBlocked={false} onSend={onSend} onStop={() => {}} allowUploads
        uploadLimits={{ maxSizeBytes: 10 * 1024 * 1024, maxAttachments: 2, allowedMimeTypes: ['image/png', 'application/pdf'] }} />)
    const ui = within(container)
    const input = container.querySelector('input[type=file]')!
    fireEvent.change(input, { target: { files: [new File(['png'], 'image.png', { type: 'image/png' })] } })
    expect(ui.getByRole('button', { name: 'Send' })).toBeDisabled()
    expect(await ui.findByRole('img', { name: 'image.png' })).toHaveAttribute('src', 'data:image/png;base64,cG5n')
    fireEvent.change(input, { target: { files: [new File(['bad'], 'audio.mp3', { type: 'audio/mpeg' })] } })
    expect(await ui.findByRole('alert')).toHaveTextContent('not supported')
    fireEvent.click(ui.getByRole('button', { name: 'Send' }))
    expect(onSend).toHaveBeenCalledWith('', [expect.objectContaining({ name: 'image.png', kind: 'image' })])
})

it('refuses a file that would take the message over the combined cap', async () => {
    const { container } = render(<Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} allowUploads
        uploadLimits={{ maxSizeBytes: 6, maxAttachments: 3, maxTotalBytes: 8, allowedMimeTypes: [] }} />)
    const ui = within(container)
    const input = container.querySelector('input[type=file]')!
    fireEvent.change(input, { target: { files: [new File(['abcdef'], 'first.txt', { type: 'text/plain' })] } })
    expect(await ui.findByText('first.txt')).toBeInTheDocument()
    fireEvent.change(input, { target: { files: [new File(['ghi'], 'second.txt', { type: 'text/plain' })] } })
    expect(await ui.findByRole('alert')).toHaveTextContent('total at most')
    expect(ui.queryByText('second.txt')).toBeNull()
})

it.each([
    ['readme.md', '', 'text/markdown'],
    ['config.toml', '', 'application/toml'],
    ['main.ts', 'video/mp2t', 'text/x-typescript'],
    ['table.csv', 'application/vnd.ms-excel', 'text/csv'],
])('declares %s (browser type %j) as %s, the spelling the server allows', async (name, browserType, declared) => {
    const onSend = vi.fn()
    const { container } = render(<Composer sendBlocked={false} onSend={onSend} onStop={() => {}} allowUploads
        uploadLimits={{ maxSizeBytes: 1024, maxAttachments: 2, allowedMimeTypes: ['text/markdown', 'application/toml', 'text/x-typescript', 'text/csv'] }} />)
    const ui = within(container)
    fireEvent.change(container.querySelector('input[type=file]')!, { target: { files: [new File(['x'], name, { type: browserType })] } })
    expect(await ui.findByText(name)).toBeInTheDocument()
    fireEvent.click(ui.getByRole('button', { name: 'Send' }))
    expect(onSend).toHaveBeenCalledWith('', [expect.objectContaining({ name, mimeType: declared, kind: 'document' })])
})

it('still refuses a file whose extension the server does not allow either', async () => {
    const { container } = render(<Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} allowUploads
        uploadLimits={{ maxSizeBytes: 1024, maxAttachments: 2, allowedMimeTypes: ['text/markdown'] }} />)
    const ui = within(container)
    fireEvent.change(container.querySelector('input[type=file]')!, { target: { files: [new File(['x'], 'archive.zip', { type: '' })] } })
    expect(await ui.findByRole('alert')).toHaveTextContent('archive.zip: this file type is not supported.')
})

it('lets the picker offer the extensions of the allowed types', () => {
    const { container } = render(<Composer sendBlocked={false} onSend={() => {}} onStop={() => {}} allowUploads
        uploadLimits={{ maxSizeBytes: 1024, maxAttachments: 2, allowedMimeTypes: ['text/markdown', 'application/pdf'] }} />)
    const accept = container.querySelector('input[type=file]')!.getAttribute('accept')!.split(',')
    expect(accept).toEqual(expect.arrayContaining(['text/markdown', 'application/pdf', '.md', '.markdown', '.pdf']))
    expect(accept).not.toContain('.png')
})
