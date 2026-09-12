/** `GET /api/search` and the shape it answers with. */

export interface SearchHit {
    conversation_id: string
    title: string | null
    role: string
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
    const base = apiUrl.replace(/\/$/, '')
    return async (query, signal) => {
        const response = await fetch(`${base}/api/search?q=${encodeURIComponent(query)}`, {
            credentials: 'include',
            headers,
            signal,
        })
        if (response.status === 401) {
            onAuthError()
            throw new Error('Your session expired — sign in and try again.')
        }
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
