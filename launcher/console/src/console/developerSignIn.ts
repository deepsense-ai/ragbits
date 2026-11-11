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

/** The longest `return_to` an application sign-in keeps — the launcher's own bound. */
const MAX_RETURN_TO = 2048

/**
 * A `return_to` an application sign-in may finish at, or `null`: a same-origin relative path only
 * — starting with one `/` (not `//` nor `/\`), with no backslash, whitespace or control character,
 * at most 2048 bytes. The launcher's `console_oidc::safe_return_to` is the same rule; this copy is
 * what guards the password form, whose success the launcher never redirects.
 */
export function safeReturnTo(value: string | null | undefined): string | null {
    if (!value || !value.startsWith('/') || value.startsWith('//')) return null
    if (value.includes('\\') || /[\s\p{Cc}]/u.test(value)) return null
    return new TextEncoder().encode(value).length <= MAX_RETURN_TO ? value : null
}

/** The vetted `?return_to=` an application's sign-in link opened this page with. */
export function returnToFrom(search: string): string | null {
    return safeReturnTo(new URLSearchParams(search).get('return_to'))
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
