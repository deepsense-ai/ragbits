import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { SearchHit } from '../src/api'
import { parseSearchConfig } from '../src/api'
import { SearchPalette } from '../src/SearchPalette'
import { matchesQuery, normalizeForSearch } from '../src/text'

afterEach(cleanup)

const conversations = [
    { conversationId: 'c1', title: 'Warsaw trip', updatedAt: '2026-09-12T10:00:00Z' },
    { conversationId: 'c2', title: 'SQL plan review', updatedAt: '2026-09-11T10:00:00Z' },
]

describe('SearchPalette', () => {
    it('lists recent conversations first, then matches titles as you type', async () => {
        const search = vi.fn().mockResolvedValue([])
        render(<SearchPalette conversations={conversations} search={search} onSelect={() => {}} onClose={() => {}} />)

        const results = screen.getByTestId('conversation-search-results')
        expect(results.textContent).toMatch(/Recent.*Warsaw trip.*SQL plan review/s)

        fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'sql' } })
        expect(screen.getByTestId('search-result-c2')).toBeInTheDocument()
        expect(screen.queryByTestId('search-result-c1')).toBeNull()
    })

    it('asks the server for message matches, debounced, and does not repeat a title hit', async () => {
        const hit = (id: string): SearchHit => ({
            conversation_id: id,
            title: id === 'c1' ? 'Warsaw trip' : 'Old chat',
            role: 'assistant',
            snippet: `… the **SQL** in ${id} …`,
            timestamp: null,
            owned: true,
        })
        const search = vi.fn().mockResolvedValue([hit('c1'), hit('c9')])
        render(<SearchPalette conversations={conversations} search={search} onSelect={() => {}} onClose={() => {}} />)

        fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'wars' } })
        await waitFor(() => expect(search).toHaveBeenCalledWith('wars', expect.any(AbortSignal)))
        expect(await screen.findByTestId('search-result-c9')).toBeInTheDocument()
        // c1 already appears under Chats by title; the message hit is not a second row.
        expect(screen.getAllByTestId('search-result-c1')).toHaveLength(1)
    })

    it('opens the highlighted row on Enter and closes', async () => {
        const onSelect = vi.fn()
        const onClose = vi.fn()
        render(
            <SearchPalette conversations={conversations} search={vi.fn().mockResolvedValue([])} onSelect={onSelect} onClose={onClose} />
        )
        const input = screen.getByRole('searchbox')
        fireEvent.keyDown(input, { key: 'ArrowDown' })
        fireEvent.keyDown(input, { key: 'Enter' })
        expect(onSelect).toHaveBeenCalledWith('c2')
        expect(onClose).toHaveBeenCalled()
    })
})

describe('the matcher', () => {
    it('ignores markdown and case, and maps back to the original', () => {
        expect(matchesQuery('The **SQL** plan', 'sql plan')).toBe(true)
        expect(matchesQuery('plain', '')).toBe(false)
        const { normalized, indexMap } = normalizeForSearch('S**QL**')
        expect(normalized).toBe('sql')
        expect(indexMap).toEqual([0, 3, 4])
    })
    it('parses the announcement', () => {
        expect(parseSearchConfig({})).toBeNull()
        expect(parseSearchConfig({ enabled: true, conversation_limit: 50 })).toEqual({ enabled: true, conversationLimit: 50 })
    })
})
