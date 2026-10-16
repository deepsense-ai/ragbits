/**
 * The developer sign-in's data (ADR 0167): who a developer says they are, and what the launcher
 * offers to pick from. The page itself is `DeveloperSignIn.tsx`; this is the part worth testing
 * without a DOM.
 */

/** One developer user — what `POST /api/auth/developer/sign-in` takes and the launcher remembers. */
export interface DeveloperRecord {
    email: string
    full_name: string
    groups: string[]
    roles: string[]
    scopes: string[]
    attributes: Record<string, string>
}

/** One scope of the project's catalog, as `rb2-permissions` lists it. */
export interface CatalogScope {
    id: string
    description?: string
}

/** What `GET /api/auth/developer/users` answers. The lists are empty when the project has no
 *  permissions catalog or is not answering yet — the form then takes free text alone. */
export interface DeveloperListing {
    users: DeveloperRecord[]
    scopes: CatalogScope[]
    roles: string[]
}

/** Where the page finishes, from the `?developer=` the launcher redirected here with; `null`
 *  when the page was not asked for. */
export function developerMode(search: string): 'application' | 'console' | null {
    const mode = new URLSearchParams(search).get('developer')
    return mode === 'application' || mode === 'console' ? mode : null
}

/** A comma-separated field as a list: trimmed, empties dropped, first spelling of each kept. */
export function splitList(text: string): string[] {
    return [...new Set(text.split(',').map((value) => value.trim()).filter(Boolean))]
}

/** Picked catalog entries and typed extras, as one list. */
export function mergeList(picked: Iterable<string>, typed: string): string[] {
    return [...new Set([...picked, ...splitList(typed)])]
}

/** Attribute rows as the record's map; a row with no key is dropped, a later key wins. */
export function attributesOf(rows: Array<[string, string]>): Record<string, string> {
    const attributes: Record<string, string> = {}
    for (const [key, value] of rows) if (key.trim()) attributes[key.trim()] = value
    return attributes
}

/** The one line under a remembered user: what signing in as them will hold. */
export function summary(record: DeveloperRecord): string {
    const parts = [
        record.roles.length ? `roles: ${record.roles.join(', ')}` : '',
        record.scopes.length ? `scopes: ${record.scopes.join(', ')}` : '',
        record.groups.length ? `groups: ${record.groups.join(', ')}` : '',
    ].filter(Boolean)
    return parts.join(' · ') || 'no roles, scopes or groups'
}
