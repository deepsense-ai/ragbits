import { ApiError, createApiTransport, apiErrorDetail } from '@ragbits/agui'

/**
 * The `/api/permissions` client: one method per route, the wire shapes as the server sends them.
 * Identifiers travel in the query string or the body, never a path segment.
 */

export interface Scope {
    id: string
    description: string
    /** Declared by the application's code — listed, mappable, never deletable here. */
    declared: boolean
}

export interface RoleMapping {
    role: string
    scopes: string[]
    /** Code declares a default for this role. */
    declared: boolean
    /** A stored row replaces the default; clearing it restores the default. */
    stored: boolean
}

export interface UserAssignment {
    user_id: string
    grants: string[]
    denies: string[]
}

export interface MyPermissions {
    scopes: string[]
    roles: string[]
    admin: boolean
}

export class PermissionsApiError extends ApiError {
    declare readonly status: number
    constructor(
        status: number,
        message: string,
        response?: Response,
        detail: string | null = null
    ) {
        super(message, status, response, detail)
        this.name = 'PermissionsApiError'
    }
}

export interface PermissionsClientOptions {
    baseUrl: string
    headers?: Record<string, string>
    /** Called on a 401 — the widget's auth-expiry flow. */
    onAuthError?: () => void
}

export class PermissionsClient {
    private readonly request: ReturnType<typeof createApiTransport>

    constructor(options: PermissionsClientOptions) {
        this.request = createApiTransport({ apiUrl: options.baseUrl, headers: options.headers, onAuthError: options.onAuthError })
    }

    private async call<T>(path: string, init: RequestInit = {}): Promise<T> {
        const response = await this.request(`/api/permissions${path}`, {
            ...init,
            headers: init.body ? { 'content-type': 'application/json', ...init.headers } : init.headers,
        })
        if (!response.ok) {
            // The server's reason (an unknown scope, a lock-out) is far more useful than the status.
            const detail = await apiErrorDetail(response)
            throw new PermissionsApiError(response.status, detail ?? `Request failed (${response.status}).`, response, detail)
        }
        if (response.status === 204) return undefined as T
        return (await response.json()) as T
    }

    me(): Promise<MyPermissions> {
        return this.call<MyPermissions>('/me')
    }

    async listScopes(): Promise<Scope[]> {
        return (await this.call<{ scopes: Scope[] }>('/scopes')).scopes
    }

    addScope(id: string, description: string): Promise<Scope> {
        return this.call<Scope>('/scopes', { method: 'POST', body: JSON.stringify({ id, description }) })
    }

    removeScope(scopeId: string): Promise<void> {
        return this.call<void>(`/scopes?scope_id=${encodeURIComponent(scopeId)}`, { method: 'DELETE' })
    }

    listRoles(): Promise<{ roles: RoleMapping[]; known_roles: string[] }> {
        return this.call('/roles')
    }

    setRole(role: string, scopes: string[]): Promise<RoleMapping> {
        return this.call<RoleMapping>('/roles', { method: 'PUT', body: JSON.stringify({ role, scopes }) })
    }

    clearRole(role: string): Promise<void> {
        return this.call<void>(`/roles?role=${encodeURIComponent(role)}`, { method: 'DELETE' })
    }

    async listUsers(): Promise<UserAssignment[]> {
        return (await this.call<{ users: UserAssignment[] }>('/users')).users
    }

    async getUser(userId: string): Promise<UserAssignment> {
        const { users } = await this.call<{ users: UserAssignment[] }>(
            `/users?user_id=${encodeURIComponent(userId)}`
        )
        return users[0] ?? { user_id: userId, grants: [], denies: [] }
    }

    setUser(userId: string, grants: string[], denies: string[]): Promise<UserAssignment> {
        return this.call<UserAssignment>('/users', {
            method: 'PUT',
            body: JSON.stringify({ user_id: userId, grants, denies }),
        })
    }
}
