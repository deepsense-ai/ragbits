import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ShellSurfaces } from '@ragbits/chat'
import type { Memory, MemoryClient } from '../src/api'
import { parseMemoryConfig } from '../src/api'
import { MemoryPanel } from '../src/MemoryPanel'
import { MemorySavedNotice } from '../src/MemorySavedNotice'

afterEach(cleanup)

const entry = (id: string, content: string, extra: Partial<Memory> = {}): Memory => ({
    id,
    type: 'fact',
    layer: 'explicit',
    content,
    provenance: 'user_edit',
    source_conversation_id: null,
    source_available: true,
    confidence: 1,
    use_count: 0,
    last_used_at: '2026-09-12T00:00:00Z',
    reinforce_count: 0,
    last_reinforced_at: null,
    inactive: false,
    expires_at: null,
    valid_from: '2026-09-12T00:00:00Z',
    created_at: '2026-09-12T00:00:00Z',
    updated_at: '2026-09-12T00:00:00Z',
    ...extra,
})

function fakeClient(memories: Memory[], enabled = true): MemoryClient {
    return {
        list: vi.fn().mockResolvedValue({ enabled, memories }),
        create: vi.fn().mockImplementation(async (content: string) => entry('new', content)),
        update: vi.fn().mockImplementation(async (id: string, patch) => entry(id, patch.content ?? 'x', patch)),
        remove: vi.fn().mockResolvedValue(undefined),
        clear: vi.fn().mockResolvedValue(undefined),
        setEnabled: vi.fn().mockResolvedValue(undefined),
    }
}

describe('MemoryPanel', () => {
    it('lists what the server holds, ordered by priority, with the switch as stored', async () => {
        const client = fakeClient([entry('a', 'Prefers tea', { confidence: 0.4 }), entry('b', 'Reviews PRs early')], false)
        render(<MemoryPanel client={client} maxContentChars={280} shell={new ShellSurfaces()} open onClose={() => {}} />)

        await screen.findByText('Reviews PRs early')
        const cards = screen.getAllByTestId(/memory-card-/)
        expect(cards.map((card) => card.getAttribute('data-testid'))).toEqual(['memory-card-b', 'memory-card-a'])
        expect(screen.getByRole('switch')).not.toBeChecked()
    })

    it('adds an entry through the form and shows it first', async () => {
        const client = fakeClient([])
        render(<MemoryPanel client={client} maxContentChars={280} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText(/Nothing remembered yet/)

        fireEvent.click(screen.getByRole('button', { name: 'Add memory' }))
        fireEvent.change(screen.getByRole('textbox'), { target: { value: '  Call me Ada  ' } })
        fireEvent.click(screen.getByRole('button', { name: 'Save' }))

        await waitFor(() => expect(client.create).toHaveBeenCalledWith('Call me Ada'))
        expect(await screen.findByText('Call me Ada')).toBeInTheDocument()
    })

    it('deletes only after confirmation and rolls the switch back on failure', async () => {
        const client = fakeClient([entry('a', 'Prefers tea')])
        ;(client.setEnabled as ReturnType<typeof vi.fn>).mockRejectedValue(new Error('nope'))
        render(<MemoryPanel client={client} maxContentChars={280} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('Prefers tea')

        fireEvent.click(screen.getByRole('button', { name: 'Delete memory' }))
        expect(client.remove).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('button', { name: 'Confirm delete' }))
        await waitFor(() => expect(client.remove).toHaveBeenCalledWith('a'))
        await waitFor(() => expect(screen.queryByText('Prefers tea')).toBeNull())

        fireEvent.click(screen.getByRole('switch'))
        await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('nope'))
        expect(screen.getByRole('switch')).toBeChecked()
    })

    it('wipes the corpus only after naming what goes', async () => {
        const client = fakeClient([entry('a', 'one'), entry('b', 'two')])
        render(<MemoryPanel client={client} maxContentChars={280} shell={new ShellSurfaces()} open onClose={() => {}} />)
        await screen.findByText('one')

        fireEvent.click(screen.getByRole('button', { name: 'Delete all' }))
        expect(screen.getByText(/Forget all 2 memories\?/)).toBeInTheDocument()
        fireEvent.click(screen.getAllByRole('button', { name: 'Delete all' })[0])
        await waitFor(() => expect(client.clear).toHaveBeenCalled())
    })
})

describe('MemorySavedNotice', () => {
    it('shows what landed and can undo it through its supplied client', async () => {
        const client = fakeClient([])
        render(<MemorySavedNotice client={client} item={{ kind: 'custom', key: 'k', name: 'memory.saved', data: { memory_id: 'm1', summary: 'Likes tea' } }} />)

        expect(screen.getByText('Likes tea')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
        await waitFor(() => expect(client.remove).toHaveBeenCalledWith('m1'))
        expect(await screen.findByText('Removed')).toBeInTheDocument()
    })
})

describe('parseMemoryConfig', () => {
    it('mounts only on an enabled announcement', () => {
        expect(parseMemoryConfig({})).toBeNull()
        expect(parseMemoryConfig(undefined)).toBeNull()
        expect(parseMemoryConfig({ enabled: true, max_content_chars: 120 })).toEqual({ enabled: true, maxContentChars: 120 })
    })
})
