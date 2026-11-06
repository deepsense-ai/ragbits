import { describe, expect, it } from 'vitest'
import type { PermissionInfo, Role } from '../permissions'
import {
    describeGrant,
    draftFromRole,
    draftGrants,
    emptyRoleDraft,
    roleBody,
    setPermission,
    validateRoleDraft,
    withRole,
} from './rolesState'

const CATALOGUE: PermissionInfo[] = [
    { id: 'admin:logs:read', group: 'Logs', label: 'Read logs', help: '' },
    { id: 'admin:console:roles:manage', group: 'Console', label: 'Manage roles', help: '' },
]

const role = (id: string): Role => ({
    id,
    display_name: id,
    description: '',
    grants: [{ permission: 'admin:logs:read' }],
    built_in: false,
    created_at: '2026-09-04T00:00:00Z',
    updated_at: '2026-09-04T00:00:00Z',
})

describe('the draft', () => {
    it('ticking a permission grants it', () => {
        const draft = setPermission(emptyRoleDraft(), 'admin:logs:read', true)
        expect(draft.granted['admin:logs:read']).toBe(true)
        expect(draftGrants(draft)).toEqual([{ permission: 'admin:logs:read' }])
    })

    it('unticking removes it entirely', () => {
        const draft = setPermission(setPermission(emptyRoleDraft(), 'admin:logs:read', true), 'admin:logs:read', false)
        expect(draft.granted).toEqual({})
        expect(draftGrants(draft)).toEqual([])
    })

    it('a role round-trips through its draft', () => {
        expect(draftGrants(draftFromRole(role('log-reader')))).toEqual(role('log-reader').grants)
    })
})

describe('validateRoleDraft', () => {
    const draft = (over: Partial<ReturnType<typeof emptyRoleDraft>> = {}) => ({ ...emptyRoleDraft(), ...over })

    it('requires a slug id', () => {
        expect(validateRoleDraft(draft(), CATALOGUE, []).id).toBeTruthy()
        expect(validateRoleDraft(draft({ id: '9lives' }), CATALOGUE, []).id).toBeTruthy()
        expect(validateRoleDraft(draft({ id: 'log reader' }), CATALOGUE, []).id).toBeTruthy()
        expect(validateRoleDraft(draft({ id: 'log-reader' }), CATALOGUE, []).id).toBeUndefined()
    })

    // The launcher answers a collision with a 409 after the click; saying it in the field is the
    // same rule, arrived at before a form has been filled in.
    it('names a taken id rather than letting the launcher refuse it', () => {
        expect(validateRoleDraft(draft({ id: 'viewer' }), CATALOGUE, ['viewer']).id).toBeTruthy()
        expect(validateRoleDraft(draft({ id: 'viewer' }), CATALOGUE, []).id).toBeUndefined()
    })

    it('refuses a permission the launcher does not enforce', () => {
        const d = setPermission(draft({ id: 'ghost' }), 'projects.deploy', true)
        expect(validateRoleDraft(d, CATALOGUE, []).grants).toBeTruthy()
    })
})

describe('roleBody', () => {
    it('lower-cases the id and sends the whole grant set', () => {
        const d = setPermission({ ...emptyRoleDraft(), id: ' Log-Reader ', displayName: ' Log reader ' }, 'admin:logs:read', true)
        expect(roleBody(d)).toEqual({
            id: 'log-reader',
            display_name: 'Log reader',
            description: '',
            grants: [{ permission: 'admin:logs:read' }],
        })
    })
})

describe('withRole', () => {
    it('replaces a known role and inserts an unknown one, in id order', () => {
        const roles = [role('admin'), role('viewer')]
        const edited = { ...role('viewer'), display_name: 'Read only' }
        expect(withRole(roles, edited).map((r) => r.display_name)).toEqual(['admin', 'Read only'])
        expect(withRole(roles, role('log-reader')).map((r) => r.id)).toEqual(['admin', 'log-reader', 'viewer'])
    })
})

describe('describeGrant', () => {
    it('reads as the permission\'s label', () => {
        expect(describeGrant({ permission: 'admin:logs:read' }, CATALOGUE[0])).toBe('Read logs')
        // A permission the catalogue does not carry still renders — as its id, never as blank.
        expect(describeGrant({ permission: 'x.y' }, undefined)).toBe('x.y')
    })
})
