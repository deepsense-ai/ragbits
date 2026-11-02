import { createApiTransport, requireApiSuccess } from '@ragbits/agui'

/** `GET /api/search` and the shape it answers with. */

export interface SearchHit {
    conversation_id: string
    title: string | null
    role: string
    /** The matched message, so the opened conversation can be scrolled to it. */
    message_id: string
    /** Whether the caller wrote the matched message. */
    by_caller: boolean
    /** Who wrote a user message the caller did not, where known. */
    author_name: string | null
    snippet: string
    timestamp: string | null
    owned: boolean
}

export type SearchFn = (query: string, signal: AbortSignal) => Promise<SearchHit[]>

export function createSearch(
    apiUrl: string,
    headers: Record<string, string> | undefined,
    onAuthError: () => void
): SearchFn {
    const request = createApiTransport({ apiUrl, headers, onAuthError })
    return async (query, signal) => {
        const response = await request(`/api/search?q=${encodeURIComponent(query)}`, { signal })
        if (response.status === 401) await requireApiSuccess(response)
        if (!response.ok) throw new Error(`Search failed (${response.status}).`)
        const body = (await response.json()) as { results?: SearchHit[] }
        return Array.isArray(body.results) ? body.results : []
    }
}

/** `features.search` — the limits, so the palette can say how far back it reaches. */
export function parseSearchConfig(featureConfig: unknown): { enabled: boolean; conversationLimit: number } | null {
    const raw = (featureConfig ?? {}) as { enabled?: unknown; conversation_limit?: unknown }
    if (raw.enabled !== true) return null
    return {
        enabled: true,
        conversationLimit: typeof raw.conversation_limit === 'number' ? raw.conversation_limit : 100,
    }
}
