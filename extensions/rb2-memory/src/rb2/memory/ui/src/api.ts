import { createApiTransport, requireApiSuccess } from '@ragbits/agui'

/**
 * The `/api/memory` client: every call the panel and the saved-marker make, over the widget's
 * conventions — cookies, bearer headers in embedded mode, a 401 routed into the auth-expiry flow.
 */

export type MemoryType = 'preference' | 'fact' | 'instruction' | 'note' | 'decision'
export type MemoryLayer = 'explicit' | 'inferred'

/** A category a person picks in the panel, with how long an entry of it stays in use; `null` keeps it until deleted. */
export interface Category {
    type: MemoryType
    lifetimeDays: number | null
}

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
    /** Used in group conversations too; private to the owner's own otherwise (ADR 0193). */
    shareable: boolean
}

/** What happens to what a conversation turns up while memory is on (ADR 0191). */
export type ConsentMode = 'ask' | 'auto'

/** The user's own switch, as the server reports it after reading or changing it. */
export interface MemorySwitchState {
    enabled: boolean
    /** The consent mode that applies while memory is on, also reported while it is off; absent on a server that predates consent modes. */
    consent?: ConsentMode
}

export interface MemoryListing extends MemorySwitchState {
    memories: Memory[]
}

/** A memory waiting for the user's answer: saved only when they say so, dropped when it lapses. */
export interface MemoryProposal {
    id: string
    conversation_id: string
    action: 'create' | 'update'
    type: MemoryType
    content: string
    target_id: string | null
    /** For an update, the text it would replace; absent on older servers. */
    previous?: string | null
    created_at: string
    expires_at: string
}

/** Fields a PATCH may carry; `confidence` is the stored form of the panel's priority. */
export interface MemoryPatch {
    content?: string
    /** A new type restarts the entry's lifetime (ADR 0193). */
    type?: MemoryType
    confidence?: number
    shareable?: boolean
}

export interface MemoryClient {
    list(signal?: AbortSignal): Promise<MemoryListing>
    create(content: string, type: MemoryType): Promise<Memory>
    update(memoryId: string, patch: MemoryPatch): Promise<Memory>
    remove(memoryId: string): Promise<void>
    clear(): Promise<void>
    setEnabled(enabled: boolean): Promise<MemorySwitchState>
    setConsent(consent: ConsentMode): Promise<MemorySwitchState>
    /** The caller's waiting proposals; only one conversation's when `conversationId` is given. */
    proposals(conversationId?: string, signal?: AbortSignal): Promise<MemoryProposal[]>
    /** Save a proposal; `null` when it only strengthened an entry already stored. */
    accept(proposalId: string): Promise<Memory | null>
    dismiss(proposalId: string): Promise<void>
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
        create: (content, type) =>
            request('/api/memory', { method: 'POST', body: JSON.stringify({ content, type }) }).then(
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
            request('/api/memory/switch', { method: 'PUT', body: JSON.stringify({ enabled }) }).then(
                (r) => r.json() as Promise<MemorySwitchState>
            ),
        setConsent: (consent) =>
            request('/api/memory/switch', { method: 'PUT', body: JSON.stringify({ consent }) }).then(
                (r) => r.json() as Promise<MemorySwitchState>
            ),
        proposals: (conversationId, signal) =>
            request(
                conversationId === undefined
                    ? '/api/memory/proposals'
                    : `/api/memory/proposals?conversation_id=${encodeURIComponent(conversationId)}`,
                { signal }
            )
                .then((r) => r.json() as Promise<{ proposals: MemoryProposal[] }>)
                .then((body) => body.proposals),
        accept: (proposalId) =>
            request('/api/memory/proposals/accept', { method: 'POST', body: JSON.stringify({ proposal_id: proposalId }) })
                .then((r) => r.json() as Promise<{ memory: Memory | null }>)
                .then((body) => body.memory),
        dismiss: (proposalId) =>
            request('/api/memory/proposals/dismiss', {
                method: 'POST',
                body: JSON.stringify({ proposal_id: proposalId }),
            }).then(() => undefined),
    }
}

export interface MemoryConfig {
    enabled: true
    maxContentChars: number
    /** The consent modes a user may pick; the panel offers the choice only when there are two. */
    consentModes: ConsentMode[]
    defaultConsent: ConsentMode
    /** The categories the panel offers, in the server's order (`panel_types`, `type_lifetimes`). */
    categories: Category[]
}

const isConsentMode = (value: unknown): value is ConsentMode => value === 'ask' || value === 'auto'

const MEMORY_TYPES: ReadonlySet<string> = new Set(['preference', 'fact', 'instruction', 'note', 'decision'])

const isMemoryType = (value: unknown): value is MemoryType => typeof value === 'string' && MEMORY_TYPES.has(value)

function parseCategories(panelTypes: unknown, lifetimes: unknown): Category[] {
    const days = (lifetimes ?? {}) as Record<string, unknown>
    return (Array.isArray(panelTypes) ? panelTypes : []).filter(isMemoryType).map((type) => {
        const lifetime = days[type]
        return { type, lifetimeDays: typeof lifetime === 'number' ? lifetime : null }
    })
}

/**
 * The consent mode a switch applies while memory is on: the server's `consent`, or `fallback` (the
 * deployment default) for a server that predates consent modes.
 */
export function switchConsent(state: MemorySwitchState, fallback: ConsentMode): ConsentMode {
    return isConsentMode(state.consent) ? state.consent : fallback
}

/**
 * `features.memory` — present with `enabled: true` only when the server configured a cipher. A
 * server that predates consent modes announces none, which reads as "save at once", its behavior.
 */
export function parseMemoryConfig(featureConfig: unknown): MemoryConfig | null {
    const raw = (featureConfig ?? {}) as {
        enabled?: unknown
        max_content_chars?: unknown
        consent?: { default?: unknown; allowed?: unknown }
        panel_types?: unknown
        type_lifetimes?: unknown
    }
    if (raw.enabled !== true) return null
    const allowed = Array.isArray(raw.consent?.allowed) ? raw.consent.allowed.filter(isConsentMode) : []
    const consentModes: ConsentMode[] = allowed.length > 0 ? allowed : ['auto']
    const announced = raw.consent?.default
    return {
        enabled: true,
        maxContentChars: typeof raw.max_content_chars === 'number' ? raw.max_content_chars : 280,
        consentModes,
        defaultConsent: isConsentMode(announced) && consentModes.includes(announced) ? announced : consentModes[0],
        categories: parseCategories(raw.panel_types, raw.type_lifetimes),
    }
}
