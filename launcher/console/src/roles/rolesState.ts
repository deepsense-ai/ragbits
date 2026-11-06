/**
 * The Roles tab's read model: the draft an operator builds in the role configurator, and every
 * decision the form makes about it — pure, so the parts worth getting right are testable without a
 * DOM or a server.
 *
 * A role is a *set* of permissions, and the draft holds it as one: a map from permission id to
 * `true`. Flattening to a list happens once, at submit. A launcher runs one project (ADR 0240), so
 * a ticked permission is the whole of a grant.
 */
import type { Grant, PermissionInfo, Role } from '../permissions'

export interface RoleDraft {
    id: string
    displayName: string
    description: string
    /** Ticked permissions only. Absent key means not granted. */
    granted: Record<string, true>
}

export const emptyRoleDraft = (): RoleDraft => ({
    id: '',
    displayName: '',
    description: '',
    granted: {},
})

/** The draft that edits an existing role. */
export function draftFromRole(role: Role): RoleDraft {
    const granted: Record<string, true> = {}
    for (const grant of role.grants) granted[grant.permission] = true
    return {
        id: role.id,
        displayName: role.display_name,
        description: role.description ?? '',
        granted,
    }
}

/** Tick or untick a permission. */
export function setPermission(draft: RoleDraft, permission: string, on: boolean): RoleDraft {
    const granted = { ...draft.granted }
    if (on) granted[permission] = true
    else delete granted[permission]
    return { ...draft, granted }
}

/** The grants a draft would save. Sorted, so two equivalent drafts produce one body. */
export function draftGrants(draft: RoleDraft): Grant[] {
    return Object.keys(draft.granted)
        .sort((a, b) => a.localeCompare(b))
        .map((permission) => ({ permission }))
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

    const unknown = Object.keys(draft.granted).find(
        (permission) => !catalogue.some((entry) => entry.id === permission),
    )
    if (unknown) errors.grants = `${unknown} is not a permission this launcher enforces.`
    return errors
}

/** The `POST /api/roles` or `PATCH /api/roles/{id}` body for a draft. */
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

/** How a grant reads in a listing: the permission's label. */
export function describeGrant(grant: Grant, info: PermissionInfo | undefined): string {
    return info?.label ?? grant.permission
}
