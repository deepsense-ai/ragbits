import { createApiTransport, requireApiSuccess } from '@ragbits/agui'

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
    const transport = createApiTransport({ apiUrl, headers, onAuthError })
    const request = (path: string, init: RequestInit = {}): Promise<Response> => transport(path, {
        ...init,
        headers: init.body ? { 'content-type': 'application/json', ...init.headers } : init.headers,
    }).then(requireApiSuccess)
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
