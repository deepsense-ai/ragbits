/**
 * A project's scopes as the console sees them (ADR 0107): the catalog the application declared,
 * what each project role confers, and which users hold a scope directly.
 *
 * These are the *project's* permissions — what `rb2-permissions` gates the project's own routes
 * and tools on (ADR 0103) — and nothing to do with the console permissions a launcher role holds
 * (`../permissions.ts`, ADR 0067). The two never cross: the page is gated by launcher permissions,
 * and what it edits is a project's record, read and written through the launcher's signed relay
 * (`/ragbits/api/agents/{name}/permissions/*`), never the project's API directly.
 *
 * The rule — a user holds `(scopes of every role) ∪ grants − denies`, within the catalog, and a
 * deny wins — is the project's, and the page repeats it in one line rather than re-deriving it.
 */

/** One catalog entry, as the project serves it. */
export interface Scope {
    id: string
    description: string
    /** Declared by the application's code — listed, mappable, never editable here. */
    declared: boolean
}

/** What one project role confers. */
export interface RoleMapping {
    role: string
    scopes: string[]
    /** Code declares a default for this role. */
    declared: boolean
    /** A stored row replaces the default; clearing it restores the default. */
    stored: boolean
}

export interface RolesListing {
    roles: RoleMapping[]
    /** The role names the form should offer: declared, mapped, and whatever the application listed. */
    known_roles: string[]
}

/** One user's direct assignment. */
export interface UserAssignment {
    user_id: string
    grants: string[]
    denies: string[]
}

/** The tenants the project's application declared for the console, the default first. */
export interface TenantsPayload {
    tenants: string[]
    default: string
}

/** The relay routes, one per project resource. Identifiers ride the query, never a path segment
 *  (ADR 0054) — the launcher forwards the query whole to the project. */
export function permissionsUrl(
    project: string,
    resource: 'tenants' | 'scopes' | 'roles' | 'users',
    params: Record<string, string | undefined> = {},
): string {
    const query = new URLSearchParams()
    for (const [key, value] of Object.entries(params)) if (value) query.set(key, value)
    const suffix = query.size ? `?${query}` : ''
    return `/ragbits/api/agents/${encodeURIComponent(project)}/permissions/${resource}${suffix}`
}

/** One checkbox's change: the scope joins or leaves the selection, order kept. */
export function toggleScope(selected: string[], scopeId: string, on: boolean): string[] {
    if (on) return selected.includes(scopeId) ? selected : [...selected, scopeId]
    return selected.filter((id) => id !== scopeId)
}

/** How a mapping's provenance reads beside its role: what code declared, what an operator saved,
 *  or nothing for a role that only exists because somebody mapped it. */
export function mappingSource(mapping: RoleMapping): 'stored' | 'default' | '' {
    if (mapping.stored) return 'stored'
    return mapping.declared ? 'default' : ''
}

/** What a stored mapping's reset does, which depends on whether code has a default to fall back to. */
export function resetTitle(mapping: RoleMapping): string {
    return mapping.declared ? 'Back to the declared default' : 'Remove this mapping'
}

/** The one thing a user assignment form can get wrong on its own: a scope in both lists. The
 *  project refuses it too (422); the form says so before the save. */
export function assignmentError(grants: string[], denies: string[]): string | null {
    const both = grants.filter((id) => denies.includes(id))
    if (both.length === 0) return null
    return `A scope cannot be both granted and denied: ${both.join(', ')}.`
}

/** How a row summarises an assignment: "grants a, b · denies c". */
export function describeAssignment(assignment: UserAssignment): string {
    const parts: string[] = []
    if (assignment.grants.length) parts.push(`grants ${assignment.grants.join(', ')}`)
    if (assignment.denies.length) parts.push(`denies ${assignment.denies.join(', ')}`)
    return parts.join(' · ') || 'nothing assigned'
}

/** What the relay's refusal means to an operator. The project's own reason (an unknown scope, an
 *  undeclared tenant) is the most useful text there is; the relay's statuses need translating. */
export function relayReason(status: number, detail: string): string {
    if (status === 404 && !detail.includes('unknown project'))
        return 'This project does not ship the permissions extension, or is on a ragbits older than its console routes.'
    if (status === 503) return 'The project is not running — start it to read or change its scopes.'
    if (status === 502) return 'The project did not answer.'
    return detail || `Request failed (${status}).`
}
