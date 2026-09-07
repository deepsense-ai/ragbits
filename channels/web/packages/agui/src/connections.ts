/**
 * ConnectionsClient — the optional per-user "connections" API.
 *
 * A connection is a capability the user opts into after signing in (e.g. Google
 * Calendar), granting extra OAuth scopes on the same identity. Wraps the three
 * endpoints the unified AG-UI server exposes:
 *
 *   GET    /api/connections                 → each declared connection + whether this user has it
 *   GET    /api/connections/{id}/authorize  → a Google authorize URL to open (in a popup)
 *   DELETE /api/connections/{id}            → forget a grant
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

interface ConnectionStatusRow {
    id?: string
    display_name?: string
    description?: string | null
    connected?: boolean
    connectable?: boolean
    authorized?: boolean
}

export interface ConnectionsClientConfig {
    /** API origin, e.g. `http://localhost:8100` (no trailing `/api`). */
    baseUrl: string
    headers?: Record<string, string>
}

export class ConnectionsClient {
    private readonly baseUrl: string
    private readonly headers: Record<string, string>

    constructor(config: ConnectionsClientConfig) {
        this.baseUrl = config.baseUrl.replace(/\/$/, '')
        this.headers = config.headers ?? {}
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

    /** Every declared connection with this user's connected/disconnected status. */
    async list(): Promise<ConnectionStatus[]> {
        const response = await fetch(`${this.baseUrl}/api/connections`, {
            credentials: 'include',
            headers: this.headers,
        })
        if (!response.ok) {
            throw new Error(`GET /api/connections failed: HTTP ${response.status}`)
        }
        const payload = (await response.json()) as {
            connections?: ConnectionStatusRow[]
        }
        return (payload.connections ?? []).map((row) => ({
            id: row.id ?? '',
            displayName: row.display_name ?? (row.id ?? ''),
            description: row.description ?? null,
            connected: row.connected === true,
            connectable: row.connectable !== false,
            authorized: row.authorized !== false,
        }))
    }

    /** The Google authorize URL to open for connecting `connectionId`. */
    async authorizeUrl(
        connectionId: string,
        returnTo?: string
    ): Promise<string> {
        const query =
            returnTo !== undefined
                ? `?return_to=${encodeURIComponent(returnTo)}`
                : ''
        const response = await fetch(
            `${this.baseUrl}/api/connections/${encodeURIComponent(connectionId)}/authorize${query}`,
            { credentials: 'include', headers: this.headers }
        )
        if (!response.ok) {
            throw new Error(
                `authorize ${connectionId} failed: HTTP ${response.status}`
            )
        }
        const payload = (await response.json()) as { authorize_url?: string }
        if (typeof payload.authorize_url !== 'string') {
            throw new Error(`authorize ${connectionId} returned no URL`)
        }
        return payload.authorize_url
    }

    /** Forget the grant for `connectionId` (disconnect). */
    async disconnect(connectionId: string): Promise<void> {
        const response = await fetch(
            `${this.baseUrl}/api/connections/${encodeURIComponent(connectionId)}`,
            { method: 'DELETE', credentials: 'include', headers: this.headers }
        )
        if (!response.ok) {
            throw new Error(
                `disconnect ${connectionId} failed: HTTP ${response.status}`
            )
        }
    }
}
