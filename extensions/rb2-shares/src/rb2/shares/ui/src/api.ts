/**
 * The two calls the share dialog makes beside `HistoryClient`'s share routes: the recipient
 * suggestions the application's suggester answers, and the recipient's own "leave".
 */

export interface SuggestedUser {
    email: string
    name: string | null
    userId: string | null
}

export interface ShareApiConfig {
    apiUrl: string
    authHeaders?: Record<string, string>
    /** Route a rejected credential (401) into the widget's auth-expiry flow. */
    onAuthError?: () => void
}

function base(apiUrl: string): string {
    return apiUrl.replace(/\/$/, '')
}

/** `GET /api/users/suggest?q=` — people the caller may mean; `[]` on any failure, because a broken
 *  address book must only cost the autocomplete, never the dialog. */
export async function suggestUsers(
    config: ShareApiConfig,
    query: string,
    signal?: AbortSignal
): Promise<SuggestedUser[]> {
    const response = await fetch(
        `${base(config.apiUrl)}/api/users/suggest?${new URLSearchParams({ q: query })}`,
        { credentials: 'include', headers: config.authHeaders, signal }
    )
    if (response.status === 401) {
        config.onAuthError?.()
        return []
    }
    if (!response.ok) return []
    const payload = (await response.json()) as { users?: unknown }
    if (!Array.isArray(payload.users)) return []
    return payload.users
        .filter((u): u is { email: string; name?: unknown; user_id?: unknown } =>
            typeof u === 'object' && u !== null && typeof (u as { email?: unknown }).email === 'string'
        )
        .map((u) => ({
            email: u.email,
            name: typeof u.name === 'string' ? u.name : null,
            userId: typeof u.user_id === 'string' ? u.user_id : null,
        }))
}

/** `DELETE /api/conversations/shared` — drop the grant addressed to me. Idempotent on the server. */
export async function leaveSharedConversation(config: ShareApiConfig, conversationId: string): Promise<void> {
    const response = await fetch(
        `${base(config.apiUrl)}/api/conversations/shared?${new URLSearchParams({ conversation_id: conversationId })}`,
        { method: 'DELETE', credentials: 'include', headers: config.authHeaders }
    )
    if (response.status === 401) {
        config.onAuthError?.()
        throw new Error('Your session expired — sign in and try again.')
    }
    if (!response.ok && response.status !== 204) {
        throw new Error(`Could not leave the conversation (${response.status}).`)
    }
}

/** `features.shares` — what the server turned on. `undefined` featureConfig means the extension
 *  is not installed at all, and nothing here should render. */
export function parseSharesConfig(featureConfig: unknown): { orgLinks: boolean; userSuggest: boolean } | null {
    if (featureConfig === undefined) return null
    const raw = (featureConfig ?? {}) as { org_links?: unknown; user_suggest?: unknown }
    return { orgLinks: raw.org_links !== false, userSuggest: raw.user_suggest === true }
}
