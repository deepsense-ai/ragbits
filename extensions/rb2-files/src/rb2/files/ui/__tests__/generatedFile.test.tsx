import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { formatSize, listGeneratedFiles, parseGeneratedFile } from '../src/api'
import { GeneratedFileCard } from '../src/GeneratedFileCard'

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

const PAYLOAD = {
    file_id: 'a'.repeat(32),
    name: 'report.docx',
    mime_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    size: 2048,
    page_count: 2,
    version: 2,
    parent_id: 'b'.repeat(32),
    conversation_id: 'c1',
    download_url: `/api/files/${'a'.repeat(32)}`,
    page_urls: [`/api/files/${'a'.repeat(32)}/pages/1`, `/api/files/${'a'.repeat(32)}/pages/2`],
    created_at: '2026-09-12T10:00:00+00:00',
    metadata: { format: 'docx' },
}

describe('parseGeneratedFile', () => {
    it('reads the wire shape and refuses anything else', () => {
        const file = parseGeneratedFile(PAYLOAD)!
        expect(file.fileId).toBe('a'.repeat(32))
        expect(file.pageUrls).toHaveLength(2)
        expect(file.version).toBe(2)
        expect(file.metadata).toEqual({ format: 'docx' })
        expect(parseGeneratedFile(null)).toBeNull()
        expect(parseGeneratedFile({ name: 'no id' })).toBeNull()
    })

    it('formats sizes the way a card says them', () => {
        expect(formatSize(512)).toBe('512 B')
        expect(formatSize(2048)).toBe('2 KB')
        expect(formatSize(3 * 1024 * 1024)).toBe('3.0 MB')
    })
})

describe('listGeneratedFiles', () => {
    it('asks the listing route for one conversation and parses the rows', async () => {
        const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({ files: [PAYLOAD, {}] }) })
        vi.stubGlobal('fetch', fetchMock)
        const files = await listGeneratedFiles({ apiUrl: 'http://api/' }, 'c1')
        expect(fetchMock).toHaveBeenCalledWith(
            'http://api/api/files?conversation_id=c1',
            expect.objectContaining({ credentials: 'include' })
        )
        expect(files.map((f) => f.name)).toEqual(['report.docx'])
    })

    it('routes a 401 to the auth flow and answers nothing', async () => {
        const onAuthError = vi.fn()
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 401, json: async () => ({}) }))
        expect(await listGeneratedFiles({ apiUrl: 'http://api', onAuthError }, 'c1')).toEqual([])
        expect(onAuthError).toHaveBeenCalled()
    })
})

describe('GeneratedFileCard', () => {
    it('offers the download against the API origin and shows the first page with a way to see the rest', () => {
        const file = parseGeneratedFile(PAYLOAD)!
        render(<GeneratedFileCard file={file} access={{ baseUrl: 'http://api' }} />)
        const link = screen.getByRole('link', { name: 'Download report.docx' })
        expect(link).toHaveAttribute('href', `http://api/api/files/${'a'.repeat(32)}`)
        expect(link).toHaveAttribute('download', 'report.docx')
        expect(link).toHaveTextContent('2 KB · v2 · 2 pages')

        expect(screen.getAllByRole('img')).toHaveLength(1)
        expect(screen.getByRole('img')).toHaveAttribute('src', `http://api/api/files/${'a'.repeat(32)}/pages/1`)
        fireEvent.click(screen.getByRole('button', { name: 'Show all 2 pages' }))
        expect(screen.getAllByRole('img')).toHaveLength(2)
    })

    it('asks again for a page image that fails to load, then says so', () => {
        vi.useFakeTimers()
        const file = parseGeneratedFile(PAYLOAD)!
        render(<GeneratedFileCard file={file} access={{}} />)
        const page = `/api/files/${'a'.repeat(32)}/pages/1`

        fireEvent.error(screen.getByRole('img'))
        act(() => vi.advanceTimersByTime(500))
        expect(screen.getByRole('img')).toHaveAttribute('src', `${page}?attempt=1`)

        fireEvent.error(screen.getByRole('img'))
        act(() => vi.advanceTimersByTime(1500))
        fireEvent.error(screen.getByRole('img'))
        act(() => vi.advanceTimersByTime(4000))
        fireEvent.error(screen.getByRole('img'))
        expect(screen.getByRole('alert')).toHaveTextContent('preview failed to load')
        vi.useRealTimers()
    })

    it('fetches the bytes with the bearer headers in embedded mode instead of navigating', async () => {
        const file = parseGeneratedFile({ ...PAYLOAD, page_urls: [], page_count: 0 })!
        const blob = new Blob(['bytes'])
        const fetchMock = vi.fn().mockResolvedValue({ ok: true, blob: async () => blob })
        vi.stubGlobal('fetch', fetchMock)
        vi.stubGlobal('URL', { ...URL, createObjectURL: vi.fn(() => 'blob:x'), revokeObjectURL: vi.fn() })
        render(<GeneratedFileCard file={file} access={{ baseUrl: 'http://api', headers: { Authorization: 'Bearer t' } }} />)
        fireEvent.click(screen.getByRole('link', { name: 'Download report.docx' }))
        await waitFor(() =>
            expect(fetchMock).toHaveBeenCalledWith(
                `http://api/api/files/${'a'.repeat(32)}`,
                expect.objectContaining({ headers: { Authorization: 'Bearer t' } })
            )
        )
    })

    it('hides the pages in the compact listing form', () => {
        const file = parseGeneratedFile(PAYLOAD)!
        render(<GeneratedFileCard file={file} access={{}} showPages={false} />)
        expect(screen.queryByRole('img')).toBeNull()
    })
})
