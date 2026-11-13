/**
 * The console's mirror of the launcher's permission model (ADR 0067).
 *
 * The launcher is the gate — `admin_auth::require_permission` decides every request, and nothing
 * here is enforcement. This exists so the console can *offer* the right things: hide a nav item
 * somebody cannot open, disable a Start button on a project they may not operate, and preview what
 * a set of overrides would actually leave a person holding, all without a round trip per question.
 *
 * The resolution below is a faithful copy of `admin_roles::resolve` and `Permissions::allows`, and
 * is tested against the same cases in both languages. The rule that is easy to get subtly wrong,
 * and that the tests pin: **a deny wins wherever it sits in the list** — overrides are not applied
 * in sequence. A launcher runs one project (ADR 0240), so a grant names a permission and nothing
 * narrower.
 *
 * The catalogue itself is *not* mirrored: it arrives from `GET /api/permissions`, so a
 * permission added in Rust reaches the role builder without a second edit here, and the console
 * can never render a tick-box for something no route checks.
 */

// The ids the console itself makes chrome decisions from — which nav items to render, which
// buttons to offer. Only these few, and each is a compile-time constant so a typo is a type error
// rather than a control that silently never appears. The *catalogue* is still server-driven: the
// role builder renders whatever `GET /api/permissions` returns, never this list.
export const PROJECTS_OPERATE = 'admin:projects:operate'
// What users said is apart from what they filed for the team (ADR 0231): a report's link to its
// conversation is offered only with the first, and a deployment may withhold it from everyone.
export const CONVERSATIONS_READ = 'admin:conversations:read'
export const REPORTS_READ = 'admin:reports:read'
export const CONSOLE_USERS_READ = 'admin:console:users:read'
export const CONSOLE_USERS_MANAGE = 'admin:console:users:manage'
export const CONSOLE_ROLES_MANAGE = 'admin:console:roles:manage'
export const ANNOTATIONS_READ = 'admin:annotations:read'
export const ANNOTATIONS_MANAGE = 'admin:annotations:manage'
// A project's *scopes* (rb2-permissions, ADR 0103) as the console administers them (ADR 0107).
// These gate the console page; what the page edits are the project's own permissions, which are
// a different plane from anything in this file.
export const PROJECT_SCOPES_READ = 'admin:permissions:read'
export const PROJECT_SCOPES_MANAGE = 'admin:permissions:manage'
// A project's user directory (rb2-auth): the roles an account holds — a shared location's included.
export const PROJECT_USERS_READ = 'admin:auth:users:read'
export const PROJECT_USERS_MANAGE = 'admin:auth:users:manage'
// A project's runtime feature flags (ADR 0166): the switch on the Plugins page.
export const FEATURES_READ = 'admin:features:read'
export const FEATURES_MANAGE = 'admin:features:manage'
// A project's app config (ADR 0279): the App config page, and changing an editable value on it.
export const CONFIG_READ = 'admin:config:read'
export const CONFIG_MANAGE = 'admin:config:manage'

/** One permission a role or an override holds. */
export interface Grant {
    permission: string
}

export type Effect = 'allow' | 'deny'

/** One permission granted to, or taken from, a single console user on top of their role. */
export interface Override {
    effect: Effect
    permission: string
    /** RFC3339, canonicalized to UTC by the launcher. Absent means it stands until removed. */
    expires_at?: string | null
    note?: string | null
    granted_by?: string
    granted_at?: string
}

/** What `GET /api/me` and `/session` report, and what every offer decision reads. */
export interface Permissions {
    allow: Grant[]
    deny: Grant[]
}

/** One catalogue entry, as `GET /api/permissions` serves it. */
export interface PermissionInfo {
    id: string
    group: string
    label: string
    help: string
}

export interface Catalogue {
    permissions: PermissionInfo[]
    /** The permissions a role needs before its holder can restore anyone else's access. */
    governing: string[]
}

/** A console role as the launcher stores it. */
export interface Role {
    id: string
    display_name: string
    description: string
    grants: Grant[]
    /** Whether the launcher seeded it. Informational — a seeded role is edited like any other. */
    built_in: boolean
    created_at: string
    updated_at: string
}

export interface RolesListing {
    roles: Role[]
    /** How many console users hold each role, keyed by id. Absent key means nobody. */
    in_use: Record<string, number>
}

/** Colon hierarchy; only a terminal wildcard includes descendants. */
export function permissionMatches(grant: string, permission: string): boolean {
    return grant === permission || grant === '*' ||
        (grant.endsWith(':*') && permission.startsWith(grant.slice(0, -1)))
}

const anyCovers = (grants: Grant[], permission: string): boolean =>
    grants.some((grant) => permissionMatches(grant.permission, permission))

/** Whether `permissions` holds `permission`. */
export function allows(permissions: Permissions | undefined, permission: string): boolean {
    // An unknown set offers nothing rather than everything: the poll before `/me` lands must not
    // flash controls at somebody who will turn out not to hold them.
    if (!permissions) return false
    return anyCovers(permissions.allow, permission) && !anyCovers(permissions.deny, permission)
}

/** Whether an override still stands at `now`. An unreadable timestamp counts as expired, as the
 *  launcher counts it — the safe direction, and the same answer on both sides. */
export function liveAt(entry: Override, now: Date): boolean {
    if (!entry.expires_at) return true
    const expires = Date.parse(entry.expires_at)
    return Number.isFinite(expires) && expires > now.getTime()
}

/**
 * Resolve a role and a set of overrides into what the person actually holds — the console's
 * preview of the launcher's own answer, so an operator sees the effect of an override before they
 * save it rather than after.
 */
export function effectivePermissions(
    role: Role | undefined,
    overrides: Override[],
    now: Date,
): Permissions {
    const allow: Grant[] = role ? [...role.grants] : []
    const deny: Grant[] = []
    for (const entry of overrides) {
        if (!liveAt(entry, now)) continue
        const grant: Grant = { permission: entry.permission }
        if (entry.effect === 'allow') allow.push(grant)
        else deny.push(grant)
    }
    return { allow, deny }
}

/** The catalogue grouped for rendering, preserving the server's order — which is the form's order. */
export function byGroup(catalogue: PermissionInfo[]): [string, PermissionInfo[]][] {
    const groups: [string, PermissionInfo[]][] = []
    for (const entry of catalogue) {
        const last = groups[groups.length - 1]
        if (last && last[0] === entry.group) last[1].push(entry)
        else groups.push([entry.group, [entry]])
    }
    return groups
}

/**
 * Whether a role would still let its holder restore anyone else — the warning the role builder
 * shows *before* a save the launcher would refuse with a 409.
 */
export function canGovern(grants: Grant[], governing: string[]): boolean {
    return governing.every((permission) =>
        grants.some((grant) => permissionMatches(grant.permission, permission)),
    )
}

/** How an expiry reads in a table cell: "in 6 days", "in 3 hours", or "expired". */
export function expiresIn(entry: Override, now: Date): string | null {
    if (!entry.expires_at) return null
    const expires = Date.parse(entry.expires_at)
    if (!Number.isFinite(expires)) return 'expired'
    const seconds = Math.round((expires - now.getTime()) / 1000)
    if (seconds <= 0) return 'expired'
    if (seconds < 3600) return `in ${Math.max(1, Math.round(seconds / 60))} min`
    if (seconds < 86400) return `in ${Math.round(seconds / 3600)} h`
    return `in ${Math.round(seconds / 86400)} d`
}

/** The `datetime-local` value an expiry field shows for a stored UTC timestamp, and back again. */
export const toLocalInput = (iso: string | null | undefined): string => {
    if (!iso) return ''
    const at = new Date(iso)
    if (Number.isNaN(at.getTime())) return ''
    // `toISOString` is UTC; the input wants local wall-clock, so shift by the offset first.
    return new Date(at.getTime() - at.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

export const fromLocalInput = (value: string): string | null => {
    if (!value) return null
    const at = new Date(value)
    return Number.isNaN(at.getTime()) ? null : at.toISOString()
}

export const WORKFLOWS_READ = 'admin:workflows:read'
export const WORKFLOWS_MANAGE = 'admin:workflows:manage'
export const WORKFLOWS_RUN = 'admin:workflows:run'
// Simulations: read shows the page and its run history; run adds starting and cancelling — run
// without read offers nothing, since the page cannot be opened.
export const SIMULATIONS_READ = 'admin:simulations:read'
export const SIMULATIONS_RUN = 'admin:simulations:run'
// Tools (ADR 0169): read lists a project's declared tools; run calls one for real, as the operator.
export const TOOLS_READ = 'admin:tools:read'
export const TOOLS_RUN = 'admin:tools:run'
// Sub-agents: read lists a project's registered sub-agents; run drives one for real, as the operator —
// its model and the tools it reaches — mirroring tools.
export const SUBAGENTS_READ = 'admin:subagents:read'
export const SUBAGENTS_RUN = 'admin:subagents:run'
// Channels (ADR 0181): read lists the channels a project added, as each describes itself; manage
// changes which shared locations a channel answers in, as whom and with what (ADR 0198).
export const CHANNELS_READ = 'admin:channels:read'
export const CHANNELS_MANAGE = 'admin:channels:manage'
// A location's memory (ADR 0209): reading it and forgetting an entry are their own gates, never part of
// managing the location.
export const CHANNELS_MEMORY_READ = 'admin:channels:memory:read'
export const CHANNELS_MEMORY_MANAGE = 'admin:channels:memory:manage'

export const VECTOR_STORE_READ = 'admin:vector_store:read'
export const VECTOR_STORE_MANAGE = 'admin:vector_store:manage'

export const PETS_READ = "admin:pets:read"
export const PETS_MANAGE = "admin:pets:manage"

export const EVALUATIONS_READ = "admin:evaluations:read"
export const EVALUATIONS_MANAGE = "admin:evaluations:manage"
export const EVALUATIONS_RUN = "admin:evaluations:run"

// A/B experiments: read lists experiments and their per-variant summary; manage creates, edits,
// starts, stops and deletes one. Neither reads conversation content.
export const EXPERIMENTS_READ = "admin:experiments:read"
export const EXPERIMENTS_MANAGE = "admin:experiments:manage"
