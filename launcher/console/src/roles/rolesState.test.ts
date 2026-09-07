import { describe, expect, it } from 'vitest'
import type { PermissionInfo, Role } from '../permissions'
import {
    describeGrant,
    draftFromRole,
    draftGrants,
    emptyRoleDraft,
    roleBody,
    setPermission,
    setReach,
    toggleProject,
    validateRoleDraft,
    withRole,
} from './rolesState'

const CATALOGUE: PermissionInfo[] = [
    { id: 'logs.read', group: 'Logs', label: 'Read logs', help: '', scopable: true },
    { id: 'console.roles.manage', group: 'Console', label: 'Manage roles', help: '', scopable: false },
]

const role = (id: string): Role => ({
    id,
    display_name: id,
    description: '',
    grants: [{ permission: 'logs.read', projects: ['travel'] }],
    built_in: false,
    created_at: '2026-09-04T00:00:00Z',
    updated_at: '2026-09-04T00:00:00Z',
})

describe('the draft', () => {
    it('ticking a permission defaults it to every project', () => {
        const draft = setPermission(emptyRoleDraft(), 'logs.read', true)
        expect(draft.reach['logs.read']).toEqual({ all: true, projects: [] })
        expect(draftGrants(draft)).toEqual([{ permission: 'logs.read' }])
    })

    it('unticking removes it entirely rather than leaving an empty reach', () => {
        const draft = setPermission(setPermission(emptyRoleDraft(), 'logs.read', true), 'logs.read', false)
        expect(draft.reach).toEqual({})
        expect(draftGrants(draft)).toEqual([])
    })

    // Toggling "all projects" on to compare, then back off, used to be a way to lose the list you
    // had just built. The projects ride along.
    it('narrowing and widening keeps the project list', () => {
        let draft = setPermission(emptyRoleDraft(), 'logs.read', true)
        draft = setReach(draft, 'logs.read', { all: false })
        draft = toggleProject(draft, 'logs.read', 'travel')
        draft = setReach(draft, 'logs.read', { all: true })
        expect(draft.reach['logs.read'].projects).toEqual(['travel'])
        draft = setReach(draft, 'logs.read', { all: false })
        expect(draftGrants(draft)).toEqual([{ permission: 'logs.read', projects: ['travel'] }])
    })

    it('toggling a project adds then removes it, sorted', () => {
        let draft = setReach(setPermission(emptyRoleDraft(), 'logs.read', true), 'logs.read', { all: false })
        draft = toggleProject(draft, 'logs.read', 'zulu')
        draft = toggleProject(draft, 'logs.read', 'alpha')
        expect(draft.reach['logs.read'].projects).toEqual(['alpha', 'zulu'])
        draft = toggleProject(draft, 'logs.read', 'zulu')
        expect(draft.reach['logs.read'].projects).toEqual(['alpha'])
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

    it('refuses a permission narrowed to no projects', () => {
        let d = setPermission(draft({ id: 'log-reader' }), 'logs.read', true)
        d = setReach(d, 'logs.read', { all: false })
        expect(validateRoleDraft(d, CATALOGUE, []).grants).toBeTruthy()
        d = toggleProject(d, 'logs.read', 'travel')
        expect(validateRoleDraft(d, CATALOGUE, []).grants).toBeUndefined()
    })

    it('refuses narrowing a launcher-wide permission', () => {
        let d = setPermission(draft({ id: 'governor' }), 'console.roles.manage', true)
        d = setReach(d, 'console.roles.manage', { all: false, projects: ['travel'] })
        expect(validateRoleDraft(d, CATALOGUE, []).grants).toBeTruthy()
    })

    it('refuses a permission the launcher does not enforce', () => {
        const d = setPermission(draft({ id: 'ghost' }), 'projects.deploy', true)
        expect(validateRoleDraft(d, CATALOGUE, []).grants).toBeTruthy()
    })
})

describe('roleBody', () => {
    it('lower-cases the id and sends the whole grant set', () => {
        const d = setPermission({ ...emptyRoleDraft(), id: ' Log-Reader ', displayName: ' Log reader ' }, 'logs.read', true)
        expect(roleBody(d)).toEqual({
            id: 'log-reader',
            display_name: 'Log reader',
            description: '',
            grants: [{ permission: 'logs.read' }],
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
    it('names the projects, or says nothing when it reaches all of them', () => {
        expect(describeGrant({ permission: 'logs.read' }, CATALOGUE[0])).toBe('Read logs')
        expect(describeGrant({ permission: 'logs.read', projects: ['a', 'b'] }, CATALOGUE[0])).toBe('Read logs · a, b')
        // A permission the catalogue does not carry still renders — as its id, never as blank.
        expect(describeGrant({ permission: 'x.y' }, undefined)).toBe('x.y')
    })
})
