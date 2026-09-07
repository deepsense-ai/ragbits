/**
 * The Roles tab's read model: the draft an operator builds in the role configurator, and every
 * decision the form makes about it — pure, so the parts worth getting right are testable without a
 * DOM or a server.
 *
 * A role is a *set*, and the draft holds it as a map from permission id to reach. That shape is
 * what makes the form's two questions independent: ticking a permission, and — separately, and
 * only where the catalogue says the permission is scopable — narrowing it to projects. Flattening
 * to a list happens once, at submit.
 */
import type { Grant, PermissionInfo, Role } from '../permissions'

/** How far one ticked permission reaches in the draft. */
export interface DraftReach {
    /** Every project, and launcher-wide. The only shape an unscopable permission may take. */
    all: boolean
    /** The projects named when `all` is false. Kept while `all` is toggled on and off, so an
     *  operator who ticks "all projects" to compare does not lose the list they had built. */
    projects: string[]
}

export interface RoleDraft {
    id: string
    displayName: string
    description: string
    /** Ticked permissions only. Absent key means not granted. */
    reach: Record<string, DraftReach>
}

export const emptyRoleDraft = (): RoleDraft => ({
    id: '',
    displayName: '',
    description: '',
    reach: {},
})

/** The draft that edits an existing role. */
export function draftFromRole(role: Role): RoleDraft {
    const reach: Record<string, DraftReach> = {}
    for (const grant of role.grants) {
        const named = grant.projects ?? null
        reach[grant.permission] = { all: named === null, projects: named ?? [] }
    }
    return {
        id: role.id,
        displayName: role.display_name,
        description: role.description ?? '',
        reach,
    }
}

/** Tick or untick a permission. Ticking defaults to every project — the least surprising reading
 *  of a bare tick, and the only legal shape for an unscopable permission. */
export function setPermission(draft: RoleDraft, permission: string, on: boolean): RoleDraft {
    const reach = { ...draft.reach }
    if (on) reach[permission] = draft.reach[permission] ?? { all: true, projects: [] }
    else delete reach[permission]
    return { ...draft, reach }
}

/** Narrow a ticked permission to projects, or widen it back to all of them. */
export function setReach(draft: RoleDraft, permission: string, change: Partial<DraftReach>): RoleDraft {
    const current = draft.reach[permission]
    if (!current) return draft
    return { ...draft, reach: { ...draft.reach, [permission]: { ...current, ...change } } }
}

/** Add or remove one project from a permission's list. */
export function toggleProject(draft: RoleDraft, permission: string, project: string): RoleDraft {
    const current = draft.reach[permission]
    if (!current) return draft
    const projects = current.projects.includes(project)
        ? current.projects.filter((name) => name !== project)
        : [...current.projects, project].sort()
    return setReach(draft, permission, { projects })
}

/** The grants a draft would save. Sorted, so two equivalent drafts produce one body. */
export function draftGrants(draft: RoleDraft): Grant[] {
    return Object.entries(draft.reach)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([permission, reach]) => ({
            permission,
            ...(reach.all ? {} : { projects: [...reach.projects].sort() }),
        }))
}

export type RoleDraftErrors = Partial<Record<'id' | 'displayName' | 'grants', string>>

const ID_PATTERN = /^[a-z][a-z0-9-]{0,63}$/

/**
 * The launcher re-validates all of this; the form checks it to refuse before a round trip and to
 * say *which* field is wrong, which a 422 body cannot.
 *
 * `taken` is the ids that already exist, so a create names the collision rather than surfacing the
 * launcher's 409 after the click. Editing passes its own id through it.
 */
export function validateRoleDraft(
    draft: RoleDraft,
    catalogue: PermissionInfo[],
    taken: string[],
): RoleDraftErrors {
    const errors: RoleDraftErrors = {}
    const id = draft.id.trim().toLowerCase()
    if (!id) errors.id = 'An id is required — lower-case letters, digits and hyphens.'
    else if (!ID_PATTERN.test(id)) errors.id = 'Start with a letter; letters, digits and hyphens only.'
    else if (taken.includes(id)) errors.id = 'A role with that id already exists.'
    if (draft.displayName.trim().length > 120) errors.displayName = 'At most 120 characters.'

    for (const [permission, reach] of Object.entries(draft.reach)) {
        const info = catalogue.find((entry) => entry.id === permission)
        if (!info) {
            errors.grants = `${permission} is not a permission this launcher enforces.`
            break
        }
        // `Some([])` reads as "these projects" and reaches none of them — always a slip in the
        // form, never an intent, and the launcher refuses it too.
        if (!reach.all && reach.projects.length === 0) {
            errors.grants = `${info.label} is narrowed to no projects — pick some, or choose all.`
            break
        }
        if (!reach.all && !info.scopable) {
            errors.grants = `${info.label} is launcher-wide and cannot be narrowed.`
            break
        }
    }
    return errors
}

/** The `POST /ragbits/api/roles` or `PATCH /ragbits/api/roles/{id}` body for a draft. */
export function roleBody(draft: RoleDraft): Record<string, unknown> {
    return {
        id: draft.id.trim().toLowerCase(),
        display_name: draft.displayName.trim(),
        description: draft.description.trim(),
        grants: draftGrants(draft),
    }
}

/** The listing with one role updated or inserted in place, keeping id order. */
export function withRole(roles: Role[], updated: Role): Role[] {
    const known = roles.some((role) => role.id === updated.id)
    const merged = known
        ? roles.map((role) => (role.id === updated.id ? updated : role))
        : [...roles, updated]
    return merged.sort((a, b) => a.id.localeCompare(b.id))
}

/** How a role's reach reads in a listing: "all projects" or the projects it names. */
export function describeGrant(grant: Grant, info: PermissionInfo | undefined): string {
    const label = info?.label ?? grant.permission
    const named = grant.projects ?? null
    return named === null ? label : `${label} · ${named.join(', ')}`
}
