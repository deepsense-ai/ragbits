import { ApiResponseError, apiErrorDetail, createApiTransport } from './transport'
/**
 * ConnectionsClient — the optional per-user "connections" API.
 *
 * A connection is a capability the user opts into after signing in (e.g. Google
 * Calendar), granting extra OAuth scopes on the same identity. Wraps the three
 * endpoints the unified AG-UI server exposes:
 *
 *   GET    /api/connections                 → each declared connection + whether this user has it,
 *                                              and which ones a single "Connect all" would cover
 *   GET    /api/connections/{id}/authorize  → a Google authorize URL to open (in a popup)
 *   GET    /api/connections/authorize-all   → one authorize URL covering every connection above
 *   DELETE /api/connections/{id}            → forget a grant
 *
 * The popup itself opens on `/api/connections/connecting` (see `connectingUrl`).
 *
 * The connection *catalog* (names/descriptions) also rides `/api/config`, so the
 * UI can decide whether to show the panel before any authenticated call; this
 * client provides the per-user connected/disconnected status and the actions.
 */

export interface ConnectionStatus {
    id: string
    displayName: string
    description: string | null
    connected: boolean
    /**
     * Whether this connection has an interactive consent flow at all. A connection authenticated by
     * server-side configuration (a static API key) has none: its authorize and disconnect routes 404,
     * so there is nothing for the user to click. Defaults to `true` — the connections that existed
     * before this flag was added were all connectable.
     */
    connectable: boolean
    /**
     * Whether an administrator has granted this user the role the connection requires. A connection
     * that declares none is authorized for everyone. `false` means Connect would be refused with a
     * 403, so the panel says who to ask instead of offering a button that cannot work. Defaults to
     * `true`, like `connectable`: a server predating the flag gates nothing.
     */
    authorized: boolean
}

/** Everything `GET /api/connections` says about this user. */
export interface ConnectionsListing {
    connections: ConnectionStatus[]
    /**
     * The connections one merged consent would cover: those this user could still connect whose
     * consent screens can be shared (the same provider and client). Empty when fewer than two
     * qualify — a single connection's own Connect is already the whole flow — so the panel offers
     * "Connect all" exactly when the server would honour it.
     */
    connectAll: string[]
}

/**
 * The connections this user could connect right now with one click: an administrator lets them
 * (`authorized`), there is a consent flow to run (`connectable`), and they have not run it yet.
 * What the Connections entry counts, and the only rows a Connect button can help with.
 */
export function awaitingConnection(connections: readonly ConnectionStatus[]): ConnectionStatus[] {
    return connections.filter((connection) => connection.authorized && connection.connectable && !connection.connected)
}

/** The `connectionId` a merged consent's popup result carries; never a real connection's id. */
export const CONNECT_ALL_ID = '*'

interface ConnectionStatusRow {
    id?: string
    display_name?: string
    description?: string | null
    connected?: boolean
    connectable?: boolean
    authorized?: boolean
}

async function refusal(response: Response, what: string): Promise<ApiResponseError> {
    const detail = (await apiErrorDetail(response))?.trim() || null
    const reason = detail && detail.length > 300 ? `${detail.slice(0, 300)}…` : detail
    return new ApiResponseError(`${what} failed: ${reason ?? `HTTP ${response.status}`}`, response.status, response, detail)
}

export interface ConnectionsClientConfig {
    /** API base, e.g. `http://localhost:8100` or `/agent` behind a proxy prefix (no trailing `/api`). */
    baseUrl: string
    headers?: Record<string, string>
    /** Called after any 401 response, before the method throws. */
    onAuthError?: () => void
    fetchFn?: typeof fetch
}

export class ConnectionsClient {
    private readonly baseUrl: string
    private readonly request: ReturnType<typeof createApiTransport>

    constructor(config: ConnectionsClientConfig) {
        this.baseUrl = config.baseUrl.replace(/\/$/, '')
        this.request = createApiTransport({
            apiUrl: this.baseUrl,
            headers: config.headers,
            onAuthError: config.onAuthError,
            fetchFn: config.fetchFn,
        })
    }

    /**
     * The origin these calls go to — and therefore the origin the popup callback page's
     * `postMessage` arrives *from*, since that page is served by this API (not by the frontend).
     * The two commonly differ: `:8100` and `:5173` in the standard dev setup. Resolved against the
     * current document so a relative `baseUrl` (same-origin deployment) works too.
     */
    get origin(): string {
        return new URL(this.baseUrl || '/', window.location.href).origin
    }

    /**
     * The consent popup's first page, opened before the authorize URL is known: the app's own
     * result page in its connecting state when the server has one, else a plain page.
     */
    get connectingUrl(): string {
        return `${this.baseUrl}/api/connections/connecting`
    }

    /** Every declared connection with this user's connected/disconnected status. */
    async list(): Promise<ConnectionStatus[]> {
        return (await this.listing()).connections
    }

    /** `list()` plus which connections a single "Connect all" would cover. */
    async listing(): Promise<ConnectionsListing> {
        const response = await this.request('/api/connections')
        if (!response.ok) {
            throw await refusal(response, 'GET /api/connections')
        }
        const payload = (await response.json()) as {
            connections?: ConnectionStatusRow[]
            connect_all?: unknown
        }
        const connections = (payload.connections ?? []).map((row) => ({
            id: row.id ?? '',
            displayName: row.display_name ?? (row.id ?? ''),
            description: row.description ?? null,
            connected: row.connected === true,
            connectable: row.connectable !== false,
            authorized: row.authorized !== false,
        }))
        // A server predating the field offers no merged consent — the same as an empty list.
        const connectAll = Array.isArray(payload.connect_all)
            ? payload.connect_all.filter((id): id is string => typeof id === 'string')
            : []
        return { connections, connectAll }
    }

    /** The Google authorize URL to open for connecting `connectionId`. */
    async authorizeUrl(
        connectionId: string,
        returnTo?: string
    ): Promise<string> {
        return this.fetchAuthorizeUrl(
            `/api/connections/${encodeURIComponent(connectionId)}/authorize`,
            connectionId,
            returnTo
        )
    }

    /** One authorize URL for every connection the listing's `connectAll` names. */
    async authorizeAllUrl(returnTo?: string): Promise<string> {
        return this.fetchAuthorizeUrl('/api/connections/authorize-all', 'all', returnTo)
    }

    private async fetchAuthorizeUrl(
        path: string,
        label: string,
        returnTo?: string
    ): Promise<string> {
        const query =
            returnTo !== undefined
                ? `?return_to=${encodeURIComponent(returnTo)}`
                : ''
        const response = await this.request(`${path}${query}`)
        if (!response.ok) {
            throw await refusal(response, `authorize ${label}`)
        }
        const payload = (await response.json()) as { authorize_url?: string }
        if (typeof payload.authorize_url !== 'string') {
            throw new Error(`authorize ${label} returned no URL`)
        }
        return payload.authorize_url
    }

    /** Forget the grant for `connectionId` (disconnect). */
    async disconnect(connectionId: string): Promise<void> {
        const response = await this.request(
            `/api/connections/${encodeURIComponent(connectionId)}`,
            { method: 'DELETE' }
        )
        if (!response.ok) {
            throw await refusal(response, `disconnect ${connectionId}`)
        }
    }
}
