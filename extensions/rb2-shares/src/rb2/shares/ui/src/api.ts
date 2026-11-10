import { createApiTransport, requireApiSuccess } from '@ragbits/agui'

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

function requestFor(config: ShareApiConfig) {
    return createApiTransport({ apiUrl: config.apiUrl, headers: config.authHeaders, onAuthError: config.onAuthError })
}

/** `GET /api/conversations/share-suggestions?q=` — people the caller may mean; `[]` on any failure, because a broken
 *  address book must only cost the autocomplete, never the dialog. */
export async function suggestUsers(
    config: ShareApiConfig,
    query: string,
    signal?: AbortSignal
): Promise<SuggestedUser[]> {
    const response = await requestFor(config)(
        `/api/conversations/share-suggestions?${new URLSearchParams({ q: query })}`,
        { signal }
    )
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
    const response = await requestFor(config)(
        `/api/conversations/shared?${new URLSearchParams({ conversation_id: conversationId })}`,
        { method: 'DELETE' }
    )
    if (response.status === 401) await requireApiSuccess(response)
    if (!response.ok && response.status !== 204) {
        throw new Error(`Could not leave the conversation (${response.status}).`)
    }
}

/** `features.shares` — what the server turned on. `undefined` featureConfig means the extension
 *  is not installed at all, and nothing here should render. `allowReplyGrants` fails closed: only an
 *  explicit `true` lets the owner grant "Can reply". `notifies` is whether the application tells a
 *  recipient (the dialog then offers to skip it and a note); `recipientNote` is the application's
 *  line on what a recipient sees, or `null`. `recipientDomains` are the lower-cased domains a
 *  recipient's address must be at, or `null` when any address may be invited. */
export interface SharesConfig {
    orgLinks: boolean
    userSuggest: boolean
    allowReplyGrants: boolean
    notifies: boolean
    recipientNote: string | null
    recipientDomains: string[] | null
}

export function parseSharesConfig(featureConfig: unknown): SharesConfig | null {
    if (featureConfig === undefined) return null
    const raw = (featureConfig ?? {}) as {
        org_links?: unknown
        user_suggest?: unknown
        allow_reply_grants?: unknown
        notifies?: unknown
        recipient_note?: unknown
        recipient_domains?: unknown
    }
    return {
        orgLinks: raw.org_links !== false,
        userSuggest: raw.user_suggest === true,
        allowReplyGrants: raw.allow_reply_grants === true,
        notifies: raw.notifies === true,
        recipientNote: typeof raw.recipient_note === 'string' && raw.recipient_note ? raw.recipient_note : null,
        recipientDomains:
            Array.isArray(raw.recipient_domains) && raw.recipient_domains.every((d) => typeof d === 'string')
                ? raw.recipient_domains.map((d: string) => d.toLowerCase())
                : null,
    }
}
