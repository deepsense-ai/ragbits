/**
 * The `/api/memory` client: every call the panel and the saved-marker make, over the widget's
 * conventions — cookies, bearer headers in embedded mode, a 401 routed into the auth-expiry flow.
 */

export type MemoryType = 'preference' | 'fact' | 'instruction' | 'note' | 'decision'
export type MemoryLayer = 'explicit' | 'inferred'

export interface Memory {
    id: string
    type: MemoryType
    layer: MemoryLayer
    content: string
    provenance: string
    source_conversation_id: string | null
    source_available: boolean
    confidence: number
    use_count: number
    last_used_at: string
    reinforce_count: number
    last_reinforced_at: string | null
    inactive: boolean
    expires_at: string | null
    valid_from: string
    created_at: string
    updated_at: string
}

export interface MemoryListing {
    enabled: boolean
    memories: Memory[]
}

/** Fields a PATCH may carry; `confidence` is the stored form of the panel's priority. */
export interface MemoryPatch {
    content?: string
    confidence?: number
}

export interface MemoryClient {
    list(signal?: AbortSignal): Promise<MemoryListing>
    create(content: string): Promise<Memory>
    update(memoryId: string, patch: MemoryPatch): Promise<Memory>
    remove(memoryId: string): Promise<void>
    clear(): Promise<void>
    setEnabled(enabled: boolean): Promise<void>
}

export function createMemoryClient(
    apiUrl: string,
    headers: Record<string, string> | undefined,
    onAuthError: () => void
): MemoryClient {
    const base = apiUrl.replace(/\/$/, '')
    const request = async (path: string, init: RequestInit = {}): Promise<Response> => {
        const response = await fetch(`${base}${path}`, {
            credentials: 'include',
            ...init,
            headers: {
                ...(init.body ? { 'content-type': 'application/json' } : {}),
                ...headers,
                ...(init.headers as Record<string, string> | undefined),
            },
        })
        if (response.status === 401) {
            onAuthError()
            throw new Error('Your session expired — sign in and try again.')
        }
        if (!response.ok) {
            // The server's reason is more useful than a status: "memory is full" beats "422".
            const detail = await response
                .json()
                .then((body: { detail?: unknown }) => (typeof body.detail === 'string' ? body.detail : null))
                .catch(() => null)
            throw new Error(detail ?? `Request failed (${response.status}).`)
        }
        return response
    }
    return {
        list: (signal) => request('/api/memory', { signal }).then((r) => r.json() as Promise<MemoryListing>),
        create: (content) =>
            request('/api/memory', { method: 'POST', body: JSON.stringify({ content }) }).then(
                (r) => r.json() as Promise<Memory>
            ),
        update: (memoryId, patch) =>
            request('/api/memory', { method: 'PATCH', body: JSON.stringify({ memory_id: memoryId, ...patch }) }).then(
                (r) => r.json() as Promise<Memory>
            ),
        remove: (memoryId) =>
            request(`/api/memory?memory_id=${encodeURIComponent(memoryId)}`, { method: 'DELETE' }).then(() => undefined),
        clear: () => request('/api/memory/clear', { method: 'POST' }).then(() => undefined),
        setEnabled: (enabled) =>
            request('/api/memory/switch', { method: 'PUT', body: JSON.stringify({ enabled }) }).then(() => undefined),
    }
}

/** `features.memory` — present with `enabled: true` only when the server configured a cipher. */
export function parseMemoryConfig(featureConfig: unknown): { enabled: boolean; maxContentChars: number } | null {
    const raw = (featureConfig ?? {}) as { enabled?: unknown; max_content_chars?: unknown }
    if (raw.enabled !== true) return null
    return {
        enabled: true,
        maxContentChars: typeof raw.max_content_chars === 'number' ? raw.max_content_chars : 280,
    }
}

// The saved-marker renderer is mounted by the timeline, not by the plugin's `Ui`, so it cannot
// receive the client through props or context. The `Ui` binds it here while mounted.
let bound: MemoryClient | null = null

export function bindMemoryClient(client: MemoryClient | null): void {
    bound = client
}

export function boundMemoryClient(): MemoryClient | null {
    return bound
}
