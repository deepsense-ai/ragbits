import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { SearchHit } from '../src/api'
import { parseSearchConfig } from '../src/api'
import { SearchPalette } from '../src/SearchPalette'
import { matchesQuery, normalizeForSearch, queryTerms } from '../src/text'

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

        fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'review sql' } })
        expect(screen.getByTestId('search-result-c2')).toBeInTheDocument()
        expect(screen.queryByTestId('search-result-c1')).toBeNull()
    })

    it('marks the conversation on screen', () => {
        render(
            <SearchPalette conversations={conversations} search={vi.fn()} currentId="c2" onSelect={() => {}} onClose={() => {}} />
        )
        expect(screen.getByTestId('search-result-c2')).toHaveAttribute('aria-current', 'page')
        expect(screen.getByTestId('search-result-c1')).not.toHaveAttribute('aria-current')
    })

    it.each([
        // A 1000px column between a 240px rail and a 360px dock, in a 1600px window.
        { left: 240, width: 1000, padding: ['256px', '376px'] },
        // Too narrow to hold the dialog: the viewport's centre.
        { left: 0, width: 400, padding: ['', ''] },
    ])('centres the dialog over the conversation column ($width px)', ({ left, width, padding }) => {
        vi.spyOn(document.documentElement, 'clientWidth', 'get').mockReturnValue(1600)
        const column = document.createElement('div')
        column.getBoundingClientRect = () => new DOMRect(left, 0, width, 800)
        render(<SearchPalette conversations={[]} search={vi.fn()} column={column} onSelect={() => {}} onClose={() => {}} />)
        const scrim = screen.getByRole('dialog').parentElement!
        expect([scrim.style.paddingLeft, scrim.style.paddingRight]).toEqual(padding)
        vi.restoreAllMocks()
    })

    it.each(['4', 'a b'])('searches messages only once a word has two characters (%s)', (value) => {
        const search = vi.fn().mockResolvedValue([])
        render(<SearchPalette conversations={[]} search={search} onSelect={() => {}} onClose={() => {}} />)
        fireEvent.change(screen.getByRole('searchbox'), { target: { value } })
        expect(screen.getByTestId('conversation-search-results').textContent).toMatch(/at least 2 characters/)
        expect(search).not.toHaveBeenCalled()
    })

    it('opens a message hit at the message it matched', async () => {
        const onSelect = vi.fn()
        const hit: SearchHit = {
            conversation_id: 'c9',
            title: 'Old chat',
            role: 'user',
            message_id: 'u7',
            by_caller: false,
            author_name: 'Carol',
            snippet: 'the retry queue',
            timestamp: null,
            owned: true,
        }
        render(<SearchPalette conversations={[]} search={vi.fn().mockResolvedValue([hit])} onSelect={onSelect} onClose={() => {}} />)
        fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'retry' } })
        const row = await screen.findByTestId('search-result-c9')
        expect(row.textContent).toContain('Carol')
        fireEvent.click(row)
        expect(onSelect).toHaveBeenCalledWith('c9', 'u7')
    })

    it('asks the server for message matches, debounced, and does not repeat a title hit', async () => {
        const hit = (id: string): SearchHit => ({
            conversation_id: id,
            title: id === 'c1' ? 'Warsaw trip' : 'Old chat',
            role: 'assistant',
            message_id: `m-${id}`,
            by_caller: false,
            author_name: null,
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
        expect(onSelect).toHaveBeenCalledWith('c2', undefined)
        expect(onClose).toHaveBeenCalled()
    })
})

describe('the matcher', () => {
    it('ignores markdown, dashes and case, and maps back to the original', () => {
        expect(matchesQuery('The **SQL** plan', 'sql plan')).toBe(true)
        expect(matchesQuery('Start–Parse–End flow', 'flow start parse')).toBe(true)
        expect(matchesQuery('SHA-256 digest', 'sha256')).toBe(true)
        expect(matchesQuery('SQL plan', 'sql budget')).toBe(false)
        expect(queryTerms('  Python   release ')).toEqual(['python', 'release'])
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
