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

/**
 * The server's own explanation for a refusal, or `null` when it did not write one.
 *
 * Every route in `ragbits_connections` raises `HTTPException(detail=...)` with prose meant for the
 * person reading it — "requires the 'google-calendar' role — ask an administrator" is the whole
 * difference between an actionable refusal and a status code. Reporting only `HTTP 403` made a
 * missing role and a disabled account identical in the UI, which is exactly the pair a user cannot
 * tell apart by trying again.
 *
 * Defensive about the body on purpose: this response may not have come from the app at all. A
 * proxy, a gateway or the launcher can refuse the same request with plain text or HTML, so anything
 * that is not a JSON object carrying a string `detail` yields `null` and the caller falls back to
 * the status. The text is length-capped too — an error line is not the place to render whatever
 * length of body some intermediary chose.
 */
async function refusalDetail(response: Response): Promise<string | null> {
    try {
        const payload: unknown = await response.json()
        if (typeof payload !== 'object' || payload === null) return null
        const detail = (payload as { detail?: unknown }).detail
        if (typeof detail !== 'string') return null
        const trimmed = detail.trim()
        if (!trimmed) return null
        return trimmed.length > 300 ? `${trimmed.slice(0, 300)}…` : trimmed
    } catch {
        // Not JSON, or a body that cannot be read twice — neither is worth failing over.
        return null
    }
}

/** `<what> failed: <the server's reason>`, or the bare status when it gave none. */
async function refusalMessage(response: Response, what: string): Promise<string> {
    const detail = await refusalDetail(response)
    return detail ? `${what} failed: ${detail}` : `${what} failed: HTTP ${response.status}`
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

    /**
     * The consent popup's first page, opened before the authorize URL is known: the app's own
     * result page in its connecting state when the server has one (ADR 0224), else a plain page.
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
        const response = await fetch(`${this.baseUrl}/api/connections`, {
            credentials: 'include',
            headers: this.headers,
        })
        if (!response.ok) {
            throw new Error(await refusalMessage(response, 'GET /api/connections'))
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
        const response = await fetch(`${this.baseUrl}${path}${query}`, {
            credentials: 'include',
            headers: this.headers,
        })
        if (!response.ok) {
            throw new Error(await refusalMessage(response, `authorize ${label}`))
        }
        const payload = (await response.json()) as { authorize_url?: string }
        if (typeof payload.authorize_url !== 'string') {
            throw new Error(`authorize ${label} returned no URL`)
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
                await refusalMessage(response, `disconnect ${connectionId}`)
            )
        }
    }
}
